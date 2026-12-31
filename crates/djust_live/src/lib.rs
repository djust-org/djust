//! djust - Reactive server-side rendering for Django
//!
//! This is the main crate that ties together templates, virtual DOM, and
//! provides Python bindings for reactive server-side rendering.

// PyResult type annotations are required by PyO3 API
#![allow(clippy::useless_conversion)]
// Parameter only used in recursion for Python value conversion
#![allow(clippy::only_used_in_recursion)]
// TODO: Migrate to IntoPyObject when pyo3 stabilizes the new API
// See: https://pyo3.rs/v0.23.0/migration
// TEMP REMOVED: #![allow(deprecated)]

// Fast model serialization for N+1 query prevention
pub mod model_serializer;

mod child_bindings;
mod deferred_children;
mod fingerprint;
mod provenance_edits;
mod render_shape;
mod type_version;
use dashmap::DashMap;
use djust_core::html_whitespace::is_html_whitespace_only;
use djust_core::{Context, RenderEnv, Value};
use djust_templates::inheritance::FilesystemTemplateLoader;
use djust_templates::loop_cache::{LoopCacheGuard, LoopRenderCache};
use djust_templates::render_env::RenderEnvGuard;
use djust_templates::{CompiledTemplate, Template};
use djust_vdom::{
    cache_ignore_subtree_html_in, diff_in, find_paths_by_attr, parse_html_continue_with_namespace,
    parse_html_fragment, parse_html_with_namespace, reset_id_counter, splice_accumulating_subtrees,
    splice_ignore_subtrees, sync_ids, try_text_only_vdom_update_inplace, Namespace,
    SourceOpenElements, VNode,
};
use once_cell::sync::Lazy;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyTuple};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Arc;

/// Run a `_rust` entry point so that a Rust PANIC reaches Python as an
/// ordinary `Exception` instead of PyO3's `PanicException` (#2343).
///
/// # Why this exists at all
///
/// djust's error contract, as every `except Exception` in the Python package
/// assumes it, is: *a bad template gives you an error frame, not a dropped
/// socket.* `LiveViewConsumer.receive` wraps its dispatch in `except
/// Exception` → `handle_exception` → `send_json`, which turns a render error
/// into a message the client can act on while the WebSocket stays open.
///
/// That contract held only for values that ARE `Exception`s. Left to itself,
/// PyO3 catches an unwind at the FFI boundary and raises
/// `pyo3_runtime.PanicException`, whose MRO is
/// `['PanicException', 'BaseException', 'object']` — deliberately NOT an
/// `Exception`, so that a panic propagates like `KeyboardInterrupt` rather
/// than being swallowed by broad handlers. Correct for a general-purpose
/// binding; wrong for us, because it means every `except Exception` boundary
/// in djust is structurally unable to contain a panic. The blast radius of
/// `{{ x|stringformat:"" }}` was therefore the SESSION, not the render.
///
/// Nothing else can enforce this. A filter is free to index, subtract or
/// `unwrap` its way into an unwind, and no amount of fixing filters
/// one at a time makes "the engine raises rather than panics" true by
/// construction. The boundary is the only place that can, so the guarantee
/// lives here.
///
/// # This is a backstop, not a licence
///
/// A caught panic is a much worse message than a proper raise — it names an
/// internal file and line rather than the template construct at fault. Every
/// panic that reaches here is a djust bug to be fixed at its source; #2343's
/// own `stringformat` underflow was fixed in `filters.rs` as well as netted
/// here.
///
/// # What it cannot catch
///
/// An allocator ABORT is not an unwind, so `catch_unwind` never sees it and
/// the process dies regardless. That is why the padding filters cap their
/// width at `MAX_PAD_WIDTH` (#2348) and `parse_s_spec` refuses an
/// unallocatable one, rather than relying on this. Do not undo those.
/// `panic = "abort"` in a profile would likewise disable this entirely; the
/// workspace release profile does not set it, and
/// `test_panic_boundary_2343.py` fails if that ever changes.
///
/// It also does not cover ARGUMENT CONVERSION. PyO3 runs `FromPyObject` on
/// every parameter — including the recursive Python-to-`Value` converter — in
/// the generated wrapper, BEFORE the annotated function body runs, so a panic
/// in there is still a `PanicException`. Stating that plainly rather than
/// letting "the entry points are guarded" imply otherwise: the guard covers
/// everything the engine does with the arguments, not the act of receiving
/// them. Closing that gap would mean moving the conversion inside the closure
/// (taking `&Bound<'_, PyAny>` and extracting by hand at each site), which is
/// a much larger change than the panic it would net, and no such panic is
/// known — the 30,780-cell sweep in `test_panic_boundary_2343.py` reaches
/// conversion on every cell.
fn guard_panic<T>(entry: &'static str, f: impl FnOnce() -> PyResult<T>) -> PyResult<T> {
    // `AssertUnwindSafe` because essentially nothing crossing this boundary is
    // `UnwindSafe` — `Python<'_>`, `&Bound<'_, PyAny>` and `&mut self` all
    // carry interior mutability. The assertion is sound here for the reason it
    // usually is at a process boundary: the closure's state is not observed
    // again after the unwind. We return an error to Python instead of
    // resuming, so no half-updated Rust value is read back.
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(f)) {
        Ok(result) => result,
        Err(payload) => {
            // `panic!("literal")` yields a `&str`; `panic!("{x}")` and every
            // std-library panic (slice index, integer overflow, `unwrap`)
            // yield a `String`. Both are read, because the message is the only
            // diagnostic a caught panic carries — the default panic hook has
            // already printed the file:line to stderr by the time we get here.
            let detail = payload
                .downcast_ref::<&'static str>()
                .map(|s| (*s).to_string())
                .or_else(|| payload.downcast_ref::<String>().cloned())
                .unwrap_or_else(|| "panic with a non-string payload".to_string());
            Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
                "djust internal error: the Rust engine panicked in `{entry}`: {detail}. \
                 This is a bug in djust — please report it with the template that \
                 triggered it. The render was abandoned; the connection is not."
            )))
        }
    }
}

/// Global template cache - parse once, reuse for all sessions
/// Using Arc<Template> for cheap cloning across threads
#[derive(Clone)]
struct LazyDependency {
    operand: String,
    origin: Option<String>,
    bindings: Vec<(String, String)>,
    only: bool,
}
type LazyRenderOutput = (
    String,
    Vec<(usize, usize)>,
    Vec<(usize, usize, usize, String)>,
);
type RootRenderOutput = (
    String,
    Vec<(usize, usize)>,
    Vec<(usize, usize, usize, String)>,
    Vec<(usize, usize)>,
);
type PreparedOwnedDiffOutput = (
    String,
    Option<String>,
    u64,
    (Vec<(String, String)>, Vec<(String, String)>, Vec<String>),
);
type PreparedAuthenticatedPageOutput = (
    String,
    Vec<(usize, usize)>,
    Vec<(usize, usize, usize, String)>,
    Option<(usize, usize)>,
);
type CachedTemplate = (Arc<Template>, u64, bool, Vec<LazyDependency>);
mod retained;
static TEMPLATE_CACHE: Lazy<DashMap<(u64, String), CachedTemplate>> = Lazy::new(DashMap::new);
/// More templates than a project has files; cleared when full.
const TEMPLATE_CACHE_MAX: usize = 2048;

/// `RustLiveView.dj_model_fields(cache=True)` results, keyed by the exact
/// template source and template directories (N-39). Bounded: cleared when full.
type DjModelFieldsKey = (String, Vec<PathBuf>);
static DJ_MODEL_FIELDS_CACHE: Lazy<DashMap<DjModelFieldsKey, Vec<String>>> =
    Lazy::new(DashMap::new);
const DJ_MODEL_FIELDS_CACHE_MAX: usize = 512;
/// `(all, unconditional)` static dj-model bindings per template (see
/// `RustLiveView.writable_dj_model_fields`), keyed and bounded like
/// [`DJ_MODEL_FIELDS_CACHE`].
type DjModelFieldSplit = (Vec<String>, Vec<String>);
static DJ_MODEL_FIELD_SPLIT_CACHE: Lazy<DashMap<DjModelFieldsKey, DjModelFieldSplit>> =
    Lazy::new(DashMap::new);

/// `RustLiveViewBackend::dj_model_gate`: source address and length, template
/// directories, cache generation, answer.
type DjModelGate = ((usize, usize), Vec<PathBuf>, u64, bool);

/// Validated list-delta mutation operation applied through
/// [`RustLiveViewBackend::apply_state_list_deltas`] (#4528).
enum ListDeltaOp {
    Replace(usize, Value),
    Insert(usize, Value),
    Remove(usize),
}

/// A view render's dj-model frame: recording, or paused for a template with
/// no conditional binding.
enum DjModelRecording {
    Recording(djust_templates::model_bindings::Recording),
    Paused(#[allow(dead_code)] djust_templates::model_bindings::Pause),
}

/// Bumped by [`clear_dj_model_fields_cache`] so each view's memoised
/// "records dj-model bindings" answer is recomputed after a reload.
static DJ_MODEL_CACHE_GENERATION: std::sync::atomic::AtomicU64 =
    std::sync::atomic::AtomicU64::new(0);

/// Whether a view render on this thread is recording its dj-model bindings
/// and is not inside a tag whose body does not count.
#[pyfunction]
fn dj_model_recording_active() -> bool {
    djust_templates::model_bindings::is_recording()
}

/// Add the template-text dj-model bindings a raw-block tag handler declaring
/// `EMITS_BODY` rendered to the active recording (a no-op without one).
#[pyfunction]
fn record_dj_model_bindings(fields: Vec<String>) {
    djust_templates::model_bindings::record_fields(fields);
}

/// Forget every cached `dj_model_fields(cache=True)` result (hot reload, a
/// settings change, test isolation).
#[pyfunction]
fn clear_dj_model_fields_cache() {
    DJ_MODEL_FIELDS_CACHE.clear();
    DJ_MODEL_FIELD_SPLIT_CACHE.clear();
    DJ_MODEL_CACHE_GENERATION.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
}

/// Whether each view's dj-model gate may share its template walk through
/// [`DJ_MODEL_FIELD_SPLIT_CACHE`]: render caches on (`DEBUG` off), set from
/// Python by `djust._render_caches` (#4363). Off, every new view walks again,
/// as before, so a template edit is seen.
static DJ_MODEL_GATE_SHARED: std::sync::atomic::AtomicBool =
    std::sync::atomic::AtomicBool::new(false);

/// Let (or stop) the dj-model gate of every new view share the template walk
/// through the `writable_dj_model_fields(cache=True)` split cache (#4363).
#[pyfunction]
fn set_dj_model_gate_shared(enabled: bool) {
    DJ_MODEL_GATE_SHARED.store(enabled, std::sync::atomic::Ordering::Relaxed);
}

/// Serializable representation of RustLiveViewBackend for Redis storage
#[derive(Serialize, Deserialize)]
struct SerializableViewState {
    template_source: String,
    state: HashMap<String, Value>,
    last_vdom: Option<VNode>,
    version: u64,
    timestamp: f64, // Unix timestamp for session age tracking
    /// Backward-compatible tail: old snapshots default to ordinary rendering.
    #[serde(default)]
    authenticated_partial_root: bool,
    #[serde(default)]
    authenticated_model_fields: Vec<String>,
    #[serde(default)]
    potential_authenticated_partial_root: bool,
    #[serde(default)]
    template_origin: Option<String>,
    #[serde(default)]
    authenticated_view_path: Option<String>,
}

/// `RenderTiming::fast_path` values (#2532). A float so the whole timing
/// dict stays `HashMap<String, f64>` for the existing Python consumer
/// (`LiveView._rust_render_timing`); Python reads `> 0.0` as "taken".
const FAST_PATH_NONE: f64 = 0.0;
/// The fragment fast path: every changed template fragment was plain text
/// with a known VDOM text node (`fragment_text_map`), so the parse + diff
/// were skipped and `SetText` patches were produced directly from the
/// template's changed-fragment list. Only `render_with_diff` has that
/// list; `render_binary_diff` never reports this value.
const FAST_PATH_FRAGMENT: f64 = 1.0;
/// The text-region fast path: the whole-HTML byte diff mechanism. No
/// template fragment is consulted — the OLD and NEW rendered HTML are
/// compared bytewise and, when every difference lies inside text content,
/// the old VDOM's text nodes are patched in place. Two sites report it:
/// `render_with_diff` (`try_text_region_fast_path`, after the fragment path
/// could not fire — a single text span, resolved through the byte-offset
/// `text_node_index`, then `try_multi_text_region_fast_path` for up to
/// `MAX_TEXT_REGIONS` spans, #4325) and `render_binary_diff`
/// (`djust_vdom::try_text_only_vdom_update_inplace`, its only text fast
/// path — one or more text spans, resolved by walking the tree). A text
/// change that `render_with_diff` would report as `FAST_PATH_FRAGMENT` is
/// therefore reported as this value by `render_binary_diff`.
const FAST_PATH_TEXT_REGION: f64 = 2.0;
/// ADR-032: no page render at all — one bound component's subtree was
/// diffed and spliced by `patch_component_subtree`.
const FAST_PATH_COMPONENT: f64 = 3.0;

/// Per-phase timing from render_with_diff()
#[derive(Debug, Clone)]
struct RenderTiming {
    render_ms: f64,
    parse_ms: f64,
    diff_ms: f64,
    serialize_ms: f64,
    total_ms: f64,
    html_len: usize,
    /// Which parse-skipping path produced the patches — one of the
    /// `FAST_PATH_*` constants. `FAST_PATH_NONE` means html5ever parse +
    /// full VDOM diff ran. Instrumentation only (#2532): the model-backed
    /// benchmark asserts on it so a variant that silently falls through to
    /// the slow path cannot be reported as the fast one.
    fast_path: f64,
}

/// Tracks exactly the templates loaded during one render, including the
/// shared handles used by deferred `block.super` rendering. It never resolves
/// an include selector separately from the renderer.
#[derive(Clone)]
struct PartialRootRecordingLoader {
    inner: FilesystemTemplateLoader,
    possible_partial_root: Arc<std::sync::atomic::AtomicBool>,
}

impl PartialRootRecordingLoader {
    fn observe(&self, nodes: &[djust_templates::parser::Node]) {
        if partial_def_may_contain_root(nodes) {
            self.possible_partial_root
                .store(true, std::sync::atomic::Ordering::Relaxed);
        }
    }
}

fn nodes_may_contain_root(nodes: &[djust_templates::parser::Node]) -> bool {
    use djust_templates::parser::Node;
    nodes.iter().any(|node| match node {
        Node::Text(text) => {
            let text = text.to_ascii_lowercase();
            text.contains("dj-root") || text.contains("dj-view")
        }
        _ => node
            .child_lists()
            .into_iter()
            .flatten()
            .any(|children| nodes_may_contain_root(children)),
    })
}

fn partial_def_may_contain_root(nodes: &[djust_templates::parser::Node]) -> bool {
    use djust_templates::parser::Node;
    nodes.iter().any(|node| {
        matches!(node, Node::PartialDef { children, .. } if nodes_may_contain_root(children))
            || node
                .child_lists()
                .into_iter()
                .flatten()
                .any(|children| partial_def_may_contain_root(children))
    })
}

impl djust_templates::inheritance::TemplateLoader for PartialRootRecordingLoader {
    fn shared_handle(&self) -> Arc<dyn djust_templates::inheritance::TemplateLoader + Send + Sync> {
        Arc::new(self.clone())
    }
    fn shares_include_nodes(&self, name: &str) -> bool {
        self.inner.shares_include_nodes(name)
    }
    fn template_origin(&self, name: &str) -> Option<String> {
        self.inner.template_origin(name)
    }
    fn load_template(&self, name: &str) -> djust_core::Result<Vec<djust_templates::parser::Node>> {
        let nodes = self.inner.load_template(name)?;
        self.observe(&nodes);
        if name.contains('#') && nodes_may_contain_root(&nodes) {
            self.possible_partial_root
                .store(true, std::sync::atomic::Ordering::Relaxed);
        }
        Ok(nodes)
    }
    fn load_template_skipping(
        &self,
        name: &str,
        skip: &[String],
    ) -> djust_core::Result<(Vec<djust_templates::parser::Node>, Option<String>)> {
        let result = self.inner.load_template_skipping(name, skip)?;
        self.observe(&result.0);
        Ok(result)
    }
    fn load_template_cached(
        &self,
        name: &str,
    ) -> djust_core::Result<Arc<[djust_templates::parser::Node]>> {
        let nodes = self.inner.load_template_cached(name)?;
        self.observe(&nodes);
        if name.contains('#') && nodes_may_contain_root(&nodes) {
            self.possible_partial_root
                .store(true, std::sync::atomic::Ordering::Relaxed);
        }
        Ok(nodes)
    }
}

struct PreparedPartialPage {
    owned_diff_version: Option<u64>,
    /// Rows an accumulating container dropped while this page was prepared (#3647); added
    /// to the view's count only when the page is committed.
    accumulate_dropped: usize,
    child_vdom_ids: Vec<(String, String)>,
    ignore_vdom_ids: HashSet<String>,
    root_spans: Vec<(usize, usize)>,
    rendered: djust_templates::provenance::Rendered,
    authenticated: bool,
    range: Option<(usize, usize)>,
    fields: Vec<String>,
    vdom: VNode,
    namespace: Namespace,
}

/// Whether `node` is a `dj-update="append"` / `"prepend"` container named in `ids`.
fn is_accumulating_container(node: &VNode, ids: &HashSet<String>) -> bool {
    matches!(
        node.attrs.get("dj-update").map(String::as_str),
        Some("append" | "prepend")
    ) && node.attrs.get("id").is_some_and(|id| ids.contains(id))
}

/// Whether `node` or anything under it is such a container.
fn holds_accumulating_container(node: &VNode, ids: &HashSet<String>) -> bool {
    !ids.is_empty()
        && (is_accumulating_container(node, ids)
            || node
                .children
                .iter()
                .any(|child| holds_accumulating_container(child, ids)))
}

static NEXT_EPOCH: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);

/// A new, process-unique baseline stamp (``RustLiveView::epoch``).
fn next_epoch() -> u64 {
    NEXT_EPOCH.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
}

/// One view's rendered template, before it is parsed and numbered: what another
/// view of the same class can diff against its own page (`_shared_render.py`).
/// It carries no state, so nothing of the view that rendered it goes along.
#[pyclass(frozen, name = "SharedRender")]
#[derive(Clone)]
pub struct SharedRender {
    #[pyo3(get)]
    html: String,
    /// `RustLiveViewBackend::last_dj_model_bindings` of the same render.
    dj_model_bindings: Option<Vec<String>>,
}

/// A LiveView component that manages state and rendering (Rust backend)
#[pyclass(name = "RustLiveView")]
pub struct RustLiveViewBackend {
    /// Another view's rendered template, for the next `render_with_diff` to
    /// use instead of rendering (`supply_render`). Consumed by that call.
    supplied_render: Option<SharedRender>,
    /// Shared with every view of the same source: see `retained::shared_source`.
    template_source: Arc<str>,
    /// Render the full template and authenticate its selected LiveView root.
    authenticated_partial_root: bool,
    /// Model bindings from the last successfully authenticated live root.
    authenticated_model_fields: Vec<String>,
    /// The source may resolve a dynamic include to an authenticated root.
    potential_authenticated_partial_root: bool,
    /// Named source origin for relative includes in this view's full template.
    template_origin: Option<String>,
    /// Framework-supplied mount identity for an implicitly stamped root.
    authenticated_view_path: Option<String>,
    /// A single-render HTTP page awaiting final browser-page validation.
    pending_partial_page: Option<PreparedPartialPage>,
    /// COPY-ON-WRITE, and that is a performance contract (#2737).
    ///
    /// Held in exactly the shape a `Context`'s base frame wants, so a render
    /// is `Context::from_shared(self.state.clone())` — one atomic increment —
    /// rather than `from_dict(self.state.clone())`, which deep-cloned every
    /// key and every `Value` and then rebuilt them into a fresh map. That was
    /// O(entire state) on EVERY render, charged whether or not the template
    /// read any of it: ~0.63 ms per render for a view holding 5 000 opaque
    /// objects, and it is the last such charge on the LiveView path after
    /// #2733 removed the per-loop-entry one.
    ///
    /// Every mutation below goes through `Arc::make_mut`, which copies only
    /// when a render is holding the map at that moment — the same contract
    /// `ScopeFrame::values` documents, one level up.
    state: djust_core::SharedValues,
    last_vdom: Option<VNode>,
    /// `last_vdom` as MessagePack while the view sleeps (`sleep`); then
    /// `last_vdom` is `None`. Whatever reads the tree calls `wake` first, or
    /// reads it through `tree`.
    sleeping_vdom: Option<Vec<u8>>,
    /// The epoch `idle_seconds` last saw, since when, and whether the page was
    /// found too small to sleep.
    idle_mark: Option<(u64, std::time::Instant, bool)>,
    /// The namespace the parser gave `last_vdom`'s root: HTML, or SVG /
    /// MathML for a `dj-root` inside `<svg>` / `<math>`. The tree is
    /// serialized and diffed in it, so a `<style>` under `<svg><g dj-root>`
    /// is written as SVG text. `None` when not known (no tree yet, or one
    /// restored from MessagePack, which does not carry it); the
    /// parse-skipping paths are then not taken, so the next render parses.
    last_root_ns: Option<Namespace>,
    /// Cached HTML from the last render, used for text-only fast path detection.
    /// Not serialized — transient cache that's rebuilt on next render.
    last_html: Option<String>,
    /// When set, `render_with_diff` leaves the page HTML unserialized on a
    /// render that produced patches (it returns `""`): the caller sends the
    /// patches and asks `committed_html` only if the page is needed later
    /// (a WebSocket recovery). Set per render by the caller; never persisted.
    defer_html: bool,
    /// Whether the last `render_with_diff` left its HTML unserialized.
    html_deferred: bool,
    /// Version number incremented on each render, used for VDOM synchronization
    version: u64,
    /// A process-unique stamp of the current diff baseline: a new value
    /// whenever the version moves (a render, a commit, a reset), and on
    /// construction. Python reads it to tell whether anything rendered between
    /// two event turns (``_snapshot_reuse``). Not serialized.
    epoch: u64,
    /// Unix timestamp when this view was last serialized (for session age tracking)
    timestamp: f64,
    /// Template directories for {% include %} tag support
    template_dirs: Vec<PathBuf>,
    /// Keys whose values should skip auto-escaping (SafeString from Python)
    safe_keys: HashSet<String>,
    /// Per-phase timing from the last render_with_diff() call
    last_render_timing: Option<RenderTiming>,
    /// Per-node HTML cache for partial template rendering
    node_html_cache: Vec<String>,
    /// The dj-model bindings each top-level node emitted from template text
    /// when it was last rendered, parallel to `node_html_cache`: a node the
    /// partial renderer serves from the cache contributes these.
    node_binding_records: Vec<Vec<String>>,
    /// Set by `render_page_root` for the one render it runs (#4397).
    prime_page_root: bool,
    /// The dj-model bindings the last render emitted from template text, or
    /// `None` when it recorded none (see `writable_dj_model_fields`).
    last_dj_model_bindings: Option<Vec<String>>,
    /// Memo for `has_conditional_dj_model_bindings`: the source's address
    /// and length (no second reference to the shared text), dirs, cache
    /// generation and the answer. A stale answer only records when not needed
    /// or grants just the unconditional bindings.
    dj_model_gate: Option<DjModelGate>,
    /// Per-child fragments of each top-level `{% if %}` / `{% with %}` /
    /// `{% block %}`, parallel to `node_html_cache` (#4315). An entry records
    /// the top-level fragment it was rendered with and is ignored once that
    /// fragment is replaced, so a site that replaces `node_html_cache` without
    /// clearing this cannot serve stale children (the clearing sites clear
    /// both, to free the memory). Not part of the serialized state: a restored view
    /// re-renders a wrapper's children once.
    node_child_cache: djust_templates::renderer::ChildFragmentCache,
    /// Context keys that changed since the last render (None = full render)
    changed_keys: Option<HashSet<String>>,
    /// Maps template node index → (VDOM path, djust_id) for text-only fragments.
    /// Built after first render by matching fragment text to VDOM text nodes.
    fragment_text_map: Option<HashMap<usize, (Vec<usize>, String)>>,
    /// Flat list of every VDOM text node paired with its byte range in the
    /// pre-hydration HTML. Sorted by `html_start`. Used by the text-region
    /// fast path to O(log N) locate which text node owns a given byte
    /// offset, skipping the per-event linear scan of HTML + VDOM walk.
    ///
    /// Built after each full html5ever parse; cleared when the VDOM
    /// structure is invalidated (update_template, clear_state, full
    /// re-render where `last_vdom` is replaced). Subsequent fast-path
    /// renders don't modify the index because they only change text
    /// content, not text-node positions or count.
    text_node_index: Option<Vec<TextNodeEntry>>,
    /// The `id`s of the `dj-update="append"` / `"prepend"` containers that
    /// accumulate children across renders (#3639): those whose rows come from a
    /// `temporary_assigns` key, which a render lists only for the rows just
    /// assigned. Set from Python on every sync, from the template; not
    /// persisted.
    accumulate_ids: HashSet<String>,
    /// Rows without an `id` that an accumulating container dropped since Python
    /// last asked (`take_accumulate_dropped`), so it can say so once.
    accumulate_dropped: usize,
    /// Sidecar map of raw Python objects keyed by top-level context
    /// name. Populated by Python's `set_raw_py_values` so the Rust
    /// template engine can fall back to `getattr` for attributes
    /// that are not JSON-serializable (e.g. Django model instances).
    /// Not persisted across MessagePack serialize/deserialize —
    /// Python re-populates it on each sync cycle.
    raw_py_values: Option<HashMap<String, Py<PyAny>>>,
    /// Render-time handle overlay (#3936, `DJUST_CONFIG["state_models_as_handles"]`):
    /// floored model handles for the state keys that hold a model, bound in a scope ABOVE the
    /// state for each render, so a direct read, a filter operand and a custom callable see the
    /// handle while `state` (msgpack, change detection, JSON) keeps the serialized dict.
    /// Transient like `raw_py_values`: never serialized, re-set on every sync.
    render_handles: Option<Vec<(String, Value)>>,
    /// Per-item loop render cache (#1967). PERSISTENT across
    /// `render_with_diff` calls — a content-hash → rendered-fragment map that
    /// lets a pure reorder of a keyed list reuse every item subtree instead of
    /// re-rendering from the AST. Default-OFF (split-foundation #1122); enabled
    /// via `set_loop_render_cache_enabled` wired from the Python
    /// `DJUST_CONFIG['loop_render_cache_enabled']` flag. Installed into the
    /// render thread-local for the duration of each render via `LoopCacheGuard`.
    /// Transient: not part of `SerializableViewState` (rebuilt across
    /// serialize/deserialize, like `node_html_cache`).
    loop_render_cache: LoopRenderCache,
    /// Per-instance namespace stamped into this view's `<!--dj-if id=...-->`
    /// marker ids (#2686). Empty by default, so a plain LiveView's ids are
    /// byte-identical to before. Set by the Python `LiveComponent`
    /// `template_name` render entry, which renders each component instance on
    /// its OWN `RustLiveView` over the SAME template source — so without a
    /// namespace two instances both emit `if-<hash>-0` and the client, which
    /// resolves subtree patches by first match, patches the wrong instance.
    /// The `{% for %}` axis of the same problem is `Context::dj_if_loop_path`
    /// (#1832). Transient, like `loop_render_cache`.
    dj_if_id_namespace: String,
    /// The render environment as per-view config (ADR-029, #2741): the
    /// timezone, number formats and ADR-027 flag Python pushed for this
    /// view, captured on the pushing thread (`capture_render_env`) and
    /// installed into the thread-local cells by EVERY render entry under a
    /// `RenderEnvGuard` — so a render on a thread that never pushed reads the configured values, not the
    /// compiled defaults. `None` (never captured) leaves the cells alone,
    /// which is the pre-ADR-029 behaviour. Transient, like
    /// `loop_render_cache`.
    render_env: Option<RenderEnv>,
}

/// One text node of the text-region index: where its run sits in the
/// pre-hydration HTML, and its path in the tree.
///
/// Only positions (#4319): the node's text and id are read from the tree at
/// `path` when a fast path needs them, rather than kept here as a second copy
/// of every text on the page.
#[derive(Clone, Debug)]
struct TextNodeEntry {
    /// Byte offset in the pre-hydration HTML where this text node begins.
    html_start: usize,
    /// Byte offset where the HTML text run ends (exclusive).
    html_end: usize,
    /// VDOM path to this text node, as child indices (a node never has
    /// 2**32 children; `build_text_node_index` declines if one did).
    path: Box<[u32]>,
}

impl TextNodeEntry {
    /// The path as the tree and the patches spell it.
    fn path(&self) -> Vec<usize> {
        self.path.iter().map(|&i| i as usize).collect()
    }
}

/// The text node at `path`: its text and its own dj-id (empty when it has
/// none), as the index used to keep them (#4319). `None` when `path` does
/// not name a text node holding text.
fn text_node_at<'a>(vdom: &'a VNode, path: &[usize]) -> Option<(&'a str, &'a str)> {
    let node = get_vdom_node(vdom, path)?;
    if !node.is_text() {
        return None;
    }
    Some((
        node.text.as_deref()?,
        node.djust_id.as_deref().unwrap_or(""),
    ))
}

#[pymethods]
impl RustLiveViewBackend {
    #[new]
    #[pyo3(signature = (template_source, template_dirs=None))]
    fn new(template_source: String, template_dirs: Option<Vec<String>>) -> Self {
        Self {
            template_source: retained::shared_source(&template_source),
            authenticated_partial_root: false,
            authenticated_model_fields: Vec::new(),
            potential_authenticated_partial_root: false,
            template_origin: None,
            authenticated_view_path: None,
            pending_partial_page: None,
            state: Default::default(),
            last_vdom: None,
            last_root_ns: None,
            last_html: None,
            defer_html: false,
            html_deferred: false,
            version: 0,
            epoch: next_epoch(),
            timestamp: 0.0, // Will be set on first serialization
            template_dirs: template_dirs
                .unwrap_or_default()
                .into_iter()
                .map(PathBuf::from)
                .collect(),
            safe_keys: HashSet::new(),
            last_render_timing: None,
            node_html_cache: Vec::new(),
            node_binding_records: Vec::new(),
            prime_page_root: false,
            last_dj_model_bindings: None,
            supplied_render: None,
            sleeping_vdom: None,
            idle_mark: None,
            dj_model_gate: None,
            node_child_cache: Vec::new(),
            changed_keys: None,
            fragment_text_map: None,
            text_node_index: None,
            accumulate_ids: HashSet::new(),
            accumulate_dropped: 0,
            raw_py_values: None,
            render_handles: None,
            // Default-OFF (#1967 / split-foundation #1122); flipped by
            // set_loop_render_cache_enabled from the Python config flag.
            loop_render_cache: LoopRenderCache::new_state_tracked(false),
            // Empty = no namespace segment in marker ids (#2686). Only the
            // LiveComponent template_name entry sets one.
            dj_if_id_namespace: String::new(),
            // None until Python captures one (ADR-029); a pure-Rust or
            // direct-API backend reads the thread's cells as before.
            render_env: None,
        }
    }

    /// Select the full-template, authored-root rendering path.
    /// Changing the mode invalidates fragment caches while retaining the
    /// last delivered DOM so dynamic template updates can still be diffed.
    fn set_authenticated_partial_root(&mut self, enabled: bool) {
        self.pending_partial_page = None;
        if self.potential_authenticated_partial_root != enabled {
            self.potential_authenticated_partial_root = enabled;
            // Until the first successful resolved render, err on the strict side.
            self.authenticated_partial_root = enabled;
            self.authenticated_model_fields.clear();
            self.last_html = None;
            self.node_html_cache.clear();
            self.node_child_cache.clear();
            self.fragment_text_map = None;
            self.text_node_index = None;
            self.loop_render_cache.clear();
        }
    }

    fn authenticated_partial_root(&self) -> bool {
        self.authenticated_partial_root
    }

    fn potential_authenticated_partial_root(&self) -> bool {
        self.potential_authenticated_partial_root
    }

    /// Set the trusted mount identity the framework adds to bare dj-root
    /// elements. Explicit authored dj-view attributes are never overwritten.
    fn set_authenticated_view_path(&mut self, path: String) {
        self.pending_partial_page = None;
        self.authenticated_view_path = Some(path);
    }

    fn set_template_origin(&mut self, origin: Option<String>) {
        self.pending_partial_page = None;
        if self.template_origin != origin {
            self.template_origin = origin;
            // The old page's bindings do not authorize a different origin.
            self.authenticated_model_fields.clear();
            self.node_html_cache.clear();
            self.node_child_cache.clear();
            self.last_html = None;
            self.fragment_text_map = None;
            self.text_node_index = None;
            self.loop_render_cache.clear();
        }
    }

    /// Tell Rust which context keys changed since the last render.
    ///
    /// When set, `render_with_diff` / `render_binary_diff` will only re-render
    /// template nodes whose dependencies overlap these keys.
    /// Set or merge changed context keys for the next render cycle.
    /// Called from Python after _sync_state_to_rust() detects which keys changed.
    /// Merges with any previously set keys (supports multiple sync calls before render).
    fn set_changed_keys(&mut self, keys: Vec<String>) {
        match &mut self.changed_keys {
            Some(existing) => {
                existing.extend(keys);
            }
            None => {
                self.changed_keys = Some(keys.into_iter().collect());
            }
        }
    }

    /// Name the `dj-update="append"` / `"prepend"` containers (by `id`) that
    /// accumulate children across renders instead of being diffed as an
    /// ordinary list (#3639). Python works them out from the template: the
    /// containers whose rows come from a `temporary_assigns` key.
    fn set_accumulate_containers(&mut self, ids: Vec<String>) {
        self.accumulate_ids = ids.into_iter().collect();
    }

    /// How many rows without an `id` an accumulating container dropped since
    /// the last call. The client drops them too (it adds a child only by `id`).
    fn take_accumulate_dropped(&mut self) -> usize {
        std::mem::take(&mut self.accumulate_dropped)
    }

    /// Enable or disable the per-item loop render cache (#1967).
    ///
    /// Wired from the Python `DJUST_CONFIG['loop_render_cache_enabled']`
    /// flag (default False). When disabled (the default), the loop-cache code
    /// path is never taken and `render_with_diff` is byte-identical to before
    /// this feature. When enabled, position-INDEPENDENT loop bodies reuse a
    /// content-hashed fragment across renders (a pure reorder = O(0) re-renders).
    fn set_loop_render_cache_enabled(&mut self, enabled: bool) {
        self.loop_render_cache.set_enabled(enabled);
    }

    /// Whether the loop render cache is currently enabled (introspection).
    fn loop_render_cache_enabled(&self) -> bool {
        self.loop_render_cache.is_enabled()
    }

    /// Enable or disable the index-keyed per-item loop store (#4325): a loop
    /// whose item at an index hashes as it did reuses that item's output
    /// from the previous render. On by default; `djust._per_turn`
    /// `loop_item_render` switches it from the Python sync. Off drops what
    /// it holds.
    fn set_loop_item_store_enabled(&mut self, enabled: bool) {
        self.loop_render_cache.item_store_mut().set_enabled(enabled);
    }

    /// Whether the per-item loop store is enabled (introspection).
    fn loop_item_store_enabled(&self) -> bool {
        self.loop_render_cache.item_store().is_enabled()
    }

    /// Let the per-item loop store keep items whose body holds a nested
    /// `{% for %}` (#4325; `djust._per_turn` `loop_item_nested`, on by
    /// default). Changing it drops the stored items.
    fn set_loop_item_store_nested(&mut self, enabled: bool) {
        self.loop_render_cache
            .item_store_mut()
            .set_nested_enabled(enabled);
    }

    /// Whether bodies with a nested loop may be stored (introspection).
    fn loop_item_store_nested(&self) -> bool {
        self.loop_render_cache.item_store().nested_enabled()
    }

    /// Items the per-item loop store served in the most recent render.
    fn loop_item_store_hits(&self) -> u64 {
        self.loop_render_cache.item_store().hits()
    }

    /// Items the per-item loop store looked up and rendered in the most
    /// recent render.
    fn loop_item_store_misses(&self) -> u64 {
        self.loop_render_cache.item_store().misses()
    }

    /// Testing only: break the per-item loop store on purpose (1: serve a
    /// stored item whatever its value, 2: ignore length and environment, 3:
    /// hash a row's inner lists by kind only, 4: store nested-loop bodies
    /// without checking what they read), so
    /// the differential tests can prove they see a broken store. 0 restores.
    #[pyo3(name = "_set_loop_item_store_sabotage")]
    fn set_loop_item_store_sabotage(&mut self, mode: u8) {
        self.loop_render_cache.item_store_mut().set_sabotage(mode);
    }

    /// Snapshot the CALLING thread's render environment onto this view
    /// (ADR-029, #2741).
    ///
    /// Called by `RustBridgeMixin._apply_render_env` right after
    /// `djust.render_env.apply_render_env` has pushed the cells, so the
    /// snapshot is what that push made THIS thread read. Every render entry
    /// then installs it — on whatever thread the render runs — under a guard
    /// that restores the previous values afterwards. A field on the backend
    /// reaches every entry on every thread; a thread-local reaches only the
    /// thread that pushed it.
    fn capture_render_env(&mut self) {
        self.render_env = Some(djust_templates::render_env::capture());
    }

    /// Set (or clear, with `None`) this view's render environment from a
    /// `RenderEnv` value — `RenderEnv.capture()` or one a test built.
    #[pyo3(signature = (env))]
    fn set_render_env(&mut self, env: Option<PyRef<'_, RenderEnvPy>>) {
        self.pending_partial_page = None;
        self.render_env = env.map(|e| e.inner.clone());
    }

    /// This view's captured render environment, or `None` (introspection —
    /// a setter with no getter cannot be tested end to end, #2017).
    fn render_env(&self) -> Option<RenderEnvPy> {
        self.render_env.clone().map(|inner| RenderEnvPy { inner })
    }

    /// Namespace this view's `<!--dj-if id=...-->` marker ids (#2686).
    ///
    /// Marker ids are `if-<template-source-hash>-<ordinal>`, so every render of
    /// one template source produces the same ids. That is correct while one
    /// buffer contains one render of that source; it is WRONG when a parent
    /// composes several. Two `template_name` `LiveComponent` instances of the
    /// same class each render on their own `RustLiveView` with the ordinal
    /// restarting at 0, so both emit `if-<hash>-0`, and the client resolves
    /// `RemoveSubtree` / `InsertSubtree` / `MoveSubtree` by FIRST matching id —
    /// a toggle inside the second instance lands on the first.
    ///
    /// Setting a namespace appends a segment: `if-<hash>-<ordinal>-<namespace>`
    /// (and any `{% for %}` loop path follows it). The
    /// caller must pass something STABLE for the instance across renders (the
    /// component id), because the client keys DOM subtrees on these ids.
    ///
    /// Input outside `[A-Za-z0-9_]` is REFUSED (the namespace is left
    /// unchanged) rather than escaped: the value is interpolated raw into an
    /// HTML comment, and #2529 is the bug where exactly that let `-->` forge
    /// live markup.
    fn set_dj_if_id_namespace(&mut self, namespace: &str) {
        self.pending_partial_page = None;
        if namespace
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_')
        {
            self.dj_if_id_namespace = namespace.to_string();
        }
    }

    /// This view's dj-if id namespace (introspection); empty when unset.
    fn dj_if_id_namespace(&self) -> String {
        self.dj_if_id_namespace.clone()
    }

    /// Number of cache HITS in the most recent render (debug / tests).
    fn loop_render_cache_hits(&self) -> u64 {
        self.loop_render_cache.hits()
    }

    /// Number of cache MISSES (AST renders) in the most recent render
    /// (debug / tests).
    fn loop_render_cache_misses(&self) -> u64 {
        self.loop_render_cache.misses()
    }

    /// PARSE-cache reuse count for the last render (#1970 probe). The number of
    /// cached item subtrees spliced in this render. A reorder of N unchanged
    /// foster-safe keyed items yields ~N parse hits and ~0 item re-parses.
    fn loop_parse_cache_hits(&self) -> u64 {
        self.loop_render_cache.parse_hits()
    }

    /// PARSE-cache miss count for the last render (#1970 probe). The number of
    /// item subtrees parsed this render (changed/new items). A content-change of
    /// K items yields ~K parse misses.
    fn loop_parse_cache_misses(&self) -> u64 {
        self.loop_render_cache.parse_misses()
    }

    /// Set template directories for {% include %} tag support
    fn set_template_dirs(&mut self, dirs: Vec<String>) {
        self.pending_partial_page = None;
        self.template_dirs = dirs.into_iter().map(PathBuf::from).collect();
    }

    /// Set a state variable
    fn set_state(&mut self, key: String, value: Value) {
        self.pending_partial_page = None;
        self.loop_render_cache.notify_state_replaced(&key);
        std::sync::Arc::make_mut(&mut self.state).insert(key, value);
    }

    /// Update state with a dictionary
    ///
    /// Takes `&Bound<PyAny>` rather than `HashMap<String, Value>` directly
    /// (#2510, round 4): the latter is extracted via PyO3's own blanket
    /// `HashMap<K, V>: FromPyObject` impl, which holds a live iterator over
    /// the TOP-LEVEL dict and is exactly the shape this whole bug class is
    /// about — see `snapshot_context_to_value_hashmap`'s doc comment for the
    /// full reasoning. `update_state` is the literal call this issue's
    /// `AuthenticationMiddleware`/`request.user` repro goes through.
    fn update_state(&mut self, updates: &Bound<'_, PyAny>) -> PyResult<()> {
        let updates: HashMap<String, Value> =
            snapshot_context_to_value_hashmap(updates.cast::<PyDict>()?)?;
        self.apply_state_update(updates);
        Ok(())
    }

    /// Replace items of the list held under `key` in place (#4325).
    ///
    /// The item-level form of `update_state` for a list of which only a few
    /// rows changed: `values[n]` replaces item `indices[n]`, converted exactly
    /// as `update_state` converts a list's items. Returns `false` and changes
    /// NOTHING when the state does not hold a `list` under `key`, an index is
    /// out of range, or the two sequences differ in length; the caller then
    /// sends the whole value through `update_state`.
    ///
    /// Like `update_state`, it revokes every safe grant on `key` and its
    /// descendants: the caller uses it only for plain data (no `SafeString`
    /// anywhere in the list), which is what the full path would mark.
    fn update_state_items(
        &mut self,
        key: String,
        indices: Vec<usize>,
        values: &Bound<'_, PyList>,
    ) -> PyResult<bool> {
        if indices.len() != values.len() {
            return Ok(false);
        }
        let mut converted: Vec<Value> = Vec::with_capacity(indices.len());
        for value in values.iter() {
            converted.push(value.extract::<Value>()?);
        }
        Ok(self.replace_state_items(&key, indices, converted))
    }

    /// Apply ordered row deltas (`replace`, `insert`, `remove`) to the list
    /// held under `key` in place (#4528), notifying the loop caches so
    /// untouched rows skip re-hashing and re-rendering on the next turn.
    ///
    /// Each element of `ops` is a tuple:
    /// * `("replace", index, value)`
    /// * `("insert", index, value)`
    /// * `("remove", index)`
    ///
    /// Validates all operations against the evolving length BEFORE mutating
    /// `self.state` so any invalid op returns `Ok(false)` with zero side
    /// effects (the caller then sends the full list via `update_state`).
    fn apply_list_deltas(&mut self, key: String, ops: &Bound<'_, PyList>) -> PyResult<bool> {
        let initial_len = match self.state.get(&key) {
            Some(Value::List(items)) => items.len(),
            _ => return Ok(false),
        };
        let mut parsed = Vec::with_capacity(ops.len());
        let mut sim_len = initial_len;
        for entry in ops.iter() {
            let Ok(tup) = entry.cast::<PyTuple>() else {
                return Ok(false);
            };
            if tup.len() < 2 {
                return Ok(false);
            }
            let kind: String = tup.get_item(0)?.extract()?;
            let index: usize = tup.get_item(1)?.extract()?;
            match kind.as_str() {
                "replace" => {
                    if tup.len() != 3 || index >= sim_len {
                        return Ok(false);
                    }
                    let val = tup.get_item(2)?.extract::<Value>()?;
                    parsed.push(ListDeltaOp::Replace(index, val));
                }
                "insert" => {
                    if tup.len() != 3 || index > sim_len {
                        return Ok(false);
                    }
                    let val = tup.get_item(2)?.extract::<Value>()?;
                    sim_len += 1;
                    parsed.push(ListDeltaOp::Insert(index, val));
                }
                "remove" => {
                    if index >= sim_len {
                        return Ok(false);
                    }
                    sim_len -= 1;
                    parsed.push(ListDeltaOp::Remove(index));
                }
                _ => return Ok(false),
            }
        }
        Ok(self.apply_state_list_deltas(&key, parsed))
    }

    /// Drop every state key absent from `keys`, returning the removed keys
    /// (#2564).
    ///
    /// `update_state` MERGES — it is the delta entry for change-detection,
    /// and must stay that way. But a
    /// merge has no removal path: a key the Python context stopped carrying
    /// kept its last `Value`, so `{{ secret }}` kept answering after
    /// `del self.secret` — the `if self.show: ctx["secret"] = …` content gate
    /// failed OPEN. With ADR-027's lazy flag ON the class widens from strings
    /// and dicts to every plain object, because the object then lives IN the
    /// merged state with a handle instead of only in the per-render sidecar.
    ///
    /// This is the truth half: the bridge calls it with the FULL context's
    /// keys on every sync, before `update_state`. Full-context truth rather
    /// than tombstones from the Python fingerprint, because that fingerprint
    /// is emptied by `_force_full_html` on every restore — a key that
    /// vanished across a restore would never be tombstoned, while the clone
    /// still carries it.
    ///
    /// Removal REVOKES the removed keys' safe grants and their `key.`
    /// descendants, exactly as `apply_state_update` does for a replaced value
    /// (#2300): a grant cannot outlive the value it was granted for, and
    /// `set_state` re-inserts without revoking.
    ///
    /// Returns the removed keys so the caller can add them to
    /// `set_changed_keys` — a removed key is not in the changed context, so
    /// a partial render would otherwise serve its region from the node cache
    /// and the OLD text would survive.
    fn retain_state_keys(&mut self, keys: Vec<String>) -> Vec<String> {
        self.pending_partial_page = None;
        let keep: HashSet<String> = keys.into_iter().collect();
        let removed: Vec<String> = self
            .state
            .keys()
            .filter(|k| !keep.contains(*k))
            .cloned()
            .collect();
        for key in &removed {
            self.loop_render_cache.notify_state_replaced(key);
            std::sync::Arc::make_mut(&mut self.state).remove(key);
            if !self.safe_keys.is_empty() {
                self.safe_keys.remove(key);
                let prefix = format!("{key}.");
                self.safe_keys.retain(|k| !k.starts_with(&prefix));
            }
        }
        removed
    }

    /// Set the context keys that are safe (skip auto-escaping) for THIS
    /// render, replacing whatever the previous render set.
    ///
    /// Called from Python when `SafeString` values are detected.
    ///
    /// **Replaces, never accumulates (#2300).** This used to `extend`, so a
    /// key marked safe once stayed safe for the lifetime of the view — which
    /// spans every event on a WebSocket connection. A view that rendered
    /// trusted markup into `p` and later rendered an attacker-controlled `p`
    /// emitted it live, with no filter chain and no `|safe` in the template:
    ///
    /// ```text
    /// sync(view, mark_safe("<b>safe</b>"));  view.render()  // '<b>safe</b>'
    /// sync(view, "<img src=x onerror=alert(1)>");
    /// view.render()                                          // LIVE
    /// ```
    ///
    /// The caller must invoke this on EVERY render including when the key set
    /// is empty — that is the case that clears a stale grant, and it is the
    /// half a replace alone cannot fix. `set_raw_py_values` immediately below
    /// already had exactly this discipline, and the comment at its call site
    /// says why; `safe_keys` is the adjacent per-render cache that did not get
    /// it (#1646).
    fn mark_safe_keys(&mut self, keys: Vec<String>) {
        self.pending_partial_page = None;
        self.safe_keys = keys.into_iter().collect();
    }

    /// Attach a map of raw Python objects for `getattr`-fallback
    /// lookups. Called from Python's `_sync_state_to_rust()` for
    /// context values that are not JSON-serializable (e.g. Django
    /// model instances). The template engine falls back to
    /// `getattr(obj, "field")` when a nested key like
    /// `{{ user.username }}` cannot be resolved via the normal
    /// value-stack path. An empty dict clears the sidecar.
    fn set_raw_py_values(&mut self, values: HashMap<String, Py<PyAny>>) {
        self.pending_partial_page = None;
        if values.is_empty() {
            self.raw_py_values = None;
        } else {
            self.raw_py_values = Some(values);
        }
    }

    /// The cycle collector's view of the sidecar. A view owns this object and the
    /// sidecar can hold the view again (a component's parent, a bound method in
    /// the context): without these two a page rendered over HTTP is never freed.
    fn __traverse__(&self, visit: pyo3::PyVisit<'_>) -> Result<(), pyo3::PyTraverseError> {
        if let Some(values) = &self.raw_py_values {
            for value in values.values() {
                visit.call(value)?;
            }
        }
        Ok(())
    }

    fn __clear__(&mut self) {
        self.raw_py_values = None;
    }

    /// Whether a render-time handle overlay is attached (#3936). The sync skips sending an
    /// empty overlay to a view that has none (train/2.0-ah review N3: the flag-off cost).
    fn has_render_handles(&self) -> bool {
        self.render_handles.is_some()
    }

    /// Attach the render-time handle overlay (#3936). Python calls this on EVERY sync (an
    /// empty map with the flag off), so a key that left state leaves no stale handle. Each value
    /// is converted once here: a floored model proxy becomes its handle, and a raw model is
    /// re-floored by the conversion itself (defence in depth). A value that fails to convert is
    /// dropped, so its key renders from the serialized dict (fail closed).
    fn set_render_handles(&mut self, values: HashMap<String, Bound<'_, PyAny>>) {
        self.pending_partial_page = None;
        let mut handles: Vec<(String, Value)> = values
            .into_iter()
            .filter_map(|(k, v)| v.extract::<Value>().ok().map(|value| (k, value)))
            .collect();
        handles.sort_by(|a, b| a.0.cmp(&b.0));
        self.render_handles = if handles.is_empty() {
            None
        } else {
            Some(handles)
        };
    }

    /// Drop every ADR-027 live handle carried by this view's state (#2539).
    ///
    /// A handle is TRANSIENT by contract, and this is the teardown half of
    /// that contract for the one place a `Value` outlives a render:
    /// `RustLiveView.state`. It is the same discipline `set_raw_py_values`
    /// has — that one is called on EVERY sync including the empty case,
    /// precisely so a stale sidecar cannot survive a teardown — expressed for
    /// a value-borne handle instead of a name-keyed map.
    ///
    /// **Not called per render, and that is deliberate.** `update_state`
    /// MERGES, so a key whose value did not change keeps last render's
    /// `Value` — clearing every handle each render would strip the handle
    /// from exactly those entries and send their dotted lookups back to an
    /// empty `attrs` map. Called instead where the view's identity resets: a
    /// disconnect / re-mount. The msgpack round trip clears them for free
    /// (`Deserialize` restores `live: None`), so a state entry that came back
    /// from the state backend never carries one either — and, because a
    /// handle-bearing value carries an EMPTY `attrs` map, such an entry
    /// answers nothing for a dotted lookup until the next full sync
    /// re-converts it (#2570; the Python bridge always syncs before the
    /// first render of a clone).
    fn clear_live_handles(&mut self) {
        self.render_handles = None;
        self.loop_render_cache.notify_all_state_replaced();
        for value in std::sync::Arc::make_mut(&mut self.state).values_mut() {
            clear_live_handles_in(value);
        }
    }

    /// Update the template source while preserving VDOM state
    /// This allows dynamic templates to change without losing diffing capability
    fn update_template(&mut self, new_template_source: String) {
        self.pending_partial_page = None;
        // An unchanged source keeps the previous HTML and text-node index,
        // allowing a text-only VDOM update. Still rerender the full template:
        // custom filters and other external inputs can change even when no
        // tracked context key does. Loop fragments have the same constraint.
        if *self.template_source == *new_template_source {
            self.node_html_cache.clear();
            self.node_child_cache.clear();
            self.fragment_text_map = None;
            self.loop_render_cache.clear();
            return;
        }
        self.template_source = retained::shared_source(&new_template_source);
        // Bindings from the old source cannot authorize the new template.
        if self.authenticated_partial_root {
            self.authenticated_model_fields.clear();
        }
        self.node_html_cache = Vec::new(); // Invalidate partial render cache
        self.node_child_cache = Vec::new();
        self.last_html = None; // Invalidate text fast path cache
        self.fragment_text_map = None; // Invalidate fragment→VDOM map
        self.text_node_index = None; // Invalidate text-region fast-path index
                                     // The loop-cache fragments AND its body-pointer-keyed position
                                     // verdicts reference the OLD template AST — clear both (#1967), keeping
                                     // the enabled flag.
        self.loop_render_cache.clear();
    }

    /// Return the canonical 8-hex template-source hash for this view's
    /// current `template_source`. The same hash drives the
    /// `<!--dj-if id="if-<prefix>-N"-->` marker IDs used by the keyed-VDOM
    /// boundary differ (Foundation 1 of #1358) and now the
    /// per-template slot of the Redis state-backend cache key
    /// (#1362 section 1). When a template's source changes, the hash
    /// changes, so a deploy that ships a new template byte-stream gets
    /// a fresh cache entry on the next reconnect rather than a stale
    /// diff baseline. Stable across re-renders for the same source.
    fn template_hash(&self) -> PyResult<String> {
        guard_panic("template_hash", move || {
            Ok(djust_templates::parser::template_hash_hex(
                &self.template_source,
            ))
        })
    }

    /// Return the set of fields bound via static `dj-model="<field>"` in this
    /// view's CURRENT template source (and any `{% include %}`d templates).
    ///
    /// This is the immune source for the dj-model mass-assignment allowlist
    /// (CWE-915, finding #3). The values are collected from the parsed template
    /// AST's `Node::Text` literals — developer-authored template text that
    /// attacker data can NEVER reach (it only ever flows through `{{ }}`
    /// `Node::Variable` substitution at render time). This replaces the prior
    /// approach of parsing the RENDERED HTML, which was attacker-influenceable
    /// (text nodes, unquoted-interpolated attrs, `|safe`).
    ///
    /// `{% extends %}` is covered because `template_source` is the
    /// inheritance-resolved source the renderer uses; `{% include %}` is covered
    /// by loading included templates from `template_dirs`. A dynamic binding
    /// `dj-model="{{ field }}"` is NOT captured (fail-closed; opt in via
    /// `allowed_model_fields`). An unresolvable include or a parse error yields
    /// no fields for that branch (fail-closed) — it never widens the allowlist.
    ///
    /// With `cache=True` the result is kept process-wide, keyed by the exact
    /// template source and template directories (never by a short hash: this
    /// is a security allowlist), so an unchanged template is walked once
    /// instead of on every render (Point Guard N-39: a third of a page's server CPU).
    /// Only a successful walk is kept. The Python caller passes `cache=True`
    /// only while templates are cached (DEBUG off), since an `{% include %}`d
    /// file can change on disk without the source changing.
    #[pyo3(signature = (cache=false))]
    fn dj_model_fields(&self, cache: bool) -> PyResult<Vec<String>> {
        guard_panic("dj_model_fields", move || {
            if self.potential_authenticated_partial_root {
                return Ok(self.authenticated_model_fields.clone());
            }
            use djust_templates::inheritance::FilesystemTemplateLoader;
            let key = (self.template_source.to_string(), self.template_dirs.clone());
            if cache {
                if let Some(hit) = DJ_MODEL_FIELDS_CACHE.get(&key) {
                    return Ok(hit.value().clone());
                }
            }
            let loader = FilesystemTemplateLoader::new(self.template_dirs.clone());
            // Fail-closed: any error (parse failure, etc.) leaves the auto-allowlist
            // empty rather than over-allowing. The explicit `allowed_model_fields`
            // path on the Python side still applies.
            match djust_templates::extract_dj_model_fields(&self.template_source, Some(&loader)) {
                Ok(fields) => {
                    if cache {
                        if DJ_MODEL_FIELDS_CACHE.len() >= DJ_MODEL_FIELDS_CACHE_MAX {
                            DJ_MODEL_FIELDS_CACHE.clear();
                        }
                        DJ_MODEL_FIELDS_CACHE.insert(key, fields.clone());
                    }
                    Ok(fields)
                }
                Err(_) => Ok(Vec::new()),
            }
        })
    }

    /// The dj-model fields a client may write after the last render: the
    /// template's static bindings that this view's current state renders.
    ///
    /// A binding on an always-rendered path (see
    /// `djust_templates::extract_dj_model_field_split`) is granted outright. A
    /// binding inside an `{% if %}`/`{% for %}` branch, an include or a lazy
    /// site is granted only when the last render emitted it from template
    /// text (recorded during that render, `djust_templates::model_bindings`),
    /// so an untaken branch grants nothing and rendered data can never add a
    /// field. A binding in the body of a custom block tag is granted only when
    /// the tag's handler declares `EMITS_BODY`. In authenticated partial-root
    /// mode the provenance-checked fields of the committed page are returned.
    /// A failed or unrecorded render grants only the unconditional bindings.
    #[pyo3(signature = (cache=false))]
    fn writable_dj_model_fields(&self, cache: bool) -> PyResult<Vec<String>> {
        guard_panic("writable_dj_model_fields", move || {
            if self.potential_authenticated_partial_root {
                return Ok(self.authenticated_model_fields.clone());
            }
            use djust_templates::inheritance::FilesystemTemplateLoader;
            let key = (self.template_source.to_string(), self.template_dirs.clone());
            let loader = FilesystemTemplateLoader::new(self.template_dirs.clone());
            let cached = if cache {
                DJ_MODEL_FIELD_SPLIT_CACHE
                    .get(&key)
                    .map(|hit| hit.value().clone())
            } else {
                None
            };
            let (all, unconditional) = match cached {
                Some(split) => split,
                None => match djust_templates::extract_dj_model_field_split(
                    &self.template_source,
                    Some(&loader),
                ) {
                    Ok(split) => {
                        if cache {
                            if DJ_MODEL_FIELD_SPLIT_CACHE.len() >= DJ_MODEL_FIELDS_CACHE_MAX {
                                DJ_MODEL_FIELD_SPLIT_CACHE.clear();
                            }
                            DJ_MODEL_FIELD_SPLIT_CACHE.insert(key, split.clone());
                        }
                        split
                    }
                    Err(_) => return Ok(Vec::new()),
                },
            };
            if all.len() == unconditional.len() {
                return Ok(all);
            }
            let rendered = self.last_dj_model_bindings.as_deref().unwrap_or_default();
            let mut fields: Vec<String> = all
                .into_iter()
                .filter(|f| unconditional.contains(f) || rendered.contains(f))
                .collect();
            fields.sort();
            Ok(fields)
        })
    }

    /// Clear the partial-render fragment cache, forcing the next render to
    /// do a full collecting render. Keeps `last_vdom` intact so the diff
    /// baseline is preserved. Used by the partial-render correctness harness
    /// in tests to produce a control output for byte-equality comparison.
    fn clear_fragment_cache(&mut self) {
        self.node_html_cache = Vec::new();
        self.node_child_cache = Vec::new();
        self.last_html = None;
        self.fragment_text_map = None;
        self.text_node_index = None;
        // Also drop the loop-item cache so a forced full render is a true
        // uncached control (#1967) for the byte-equality harness.
        self.loop_render_cache.clear();
    }

    /// Render every node of the template again next time, but keep what the
    /// diff reads (`clear_fragment_cache` also drops the last HTML).
    fn forget_fragments(&mut self) {
        self.node_html_cache = Vec::new();
        self.node_child_cache = Vec::new();
        self.fragment_text_map = None;
        self.changed_keys = None;
        self.loop_render_cache.clear();
    }

    /// The last render's template output, for `supply_render` on another view
    /// of the same class. `None` without a render, and for a view whose page
    /// shell is rendered with it.
    fn shared_render(&self) -> Option<SharedRender> {
        if self.potential_authenticated_partial_root {
            return None;
        }
        self.last_html.clone().map(|html| SharedRender {
            html,
            dj_model_bindings: self.last_dj_model_bindings.clone(),
        })
    }

    /// Hold an idle page in as little memory as it takes to go on from it.
    ///
    /// The rendered tree is packed (about a twentieth of its size), and the
    /// caches that only make the next render faster are dropped. Nothing else
    /// changes: state, version and epoch stay, and the next call that needs
    /// the tree unpacks it. That render is a full one. Returns false, and
    /// changes nothing, when there is no tree or it packs to fewer than
    /// `min_bytes` (a small page is not worth the full render).
    fn sleep(&mut self, py: Python<'_>, min_bytes: usize) -> bool {
        if self.pending_partial_page.is_some() || self.supplied_render.is_some() {
            return false;
        }
        let Some(tree) = self.last_vdom.as_ref() else {
            return false;
        };
        let packed = match py.detach(|| rmp_serde::to_vec(tree)) {
            Ok(packed) if packed.len() >= min_bytes => packed,
            _ => {
                self.idle_mark = Some((self.epoch, std::time::Instant::now(), true));
                return false;
            }
        };
        self.last_vdom = None;
        self.sleeping_vdom = Some(packed);
        self.last_html = None;
        self.text_node_index = None;
        self.node_html_cache = Vec::new();
        self.node_binding_records = Vec::new();
        self.node_child_cache = Vec::new();
        self.fragment_text_map = None;
        self.loop_render_cache.release();
        true
    }

    /// How long the page has been seen unchanged, for a caller that asks now
    /// and then: seconds since the first call that found this epoch. `None`
    /// when there is nothing for `sleep` to do.
    fn idle_seconds(&mut self) -> Option<f64> {
        self.last_vdom.as_ref()?;
        match self.idle_mark {
            Some((epoch, since, small)) if epoch == self.epoch => {
                (!small).then(|| since.elapsed().as_secs_f64())
            }
            _ => {
                self.idle_mark = Some((self.epoch, std::time::Instant::now(), false));
                Some(0.0)
            }
        }
    }

    /// Whether the view sleeps (`sleep`).
    fn sleeping(&self) -> bool {
        self.sleeping_vdom.is_some()
    }

    /// Have the next `render_with_diff` diff `render` against this view's own
    /// page instead of rendering the template. The state is not touched, so
    /// the caller must sync all of it before the render after that one.
    fn supply_render(&mut self, render: PyRef<'_, SharedRender>) {
        self.supplied_render = Some(render.clone());
    }

    /// Get current state
    fn get_state(&self, py: Python) -> PyResult<Py<PyAny>> {
        let dict = PyDict::new(py);
        for (k, v) in self.state.iter() {
            dict.set_item(k, v.into_pyobject(py)?)?;
        }
        Ok(dict.into())
    }

    /// Render the template and return HTML
    fn render(&mut self) -> PyResult<String> {
        self.render_result(false).map(|result| result.0)
    }

    /// `render()` for a page load whose VDOM baseline comes next (#4397).
    ///
    /// Before the first diff it keeps this render's per-node output, and the
    /// next `render_with_diff()` re-renders only the nodes whose keys the state
    /// sync in between names (none, when nothing changed), exactly as an event
    /// turn's partial render does. Without it a page load evaluated the whole
    /// template twice: once for the HTML and again for the baseline.
    fn render_page_root(&mut self) -> PyResult<String> {
        self.prime_page_root = true;
        self.render_result(false).map(|result| result.0)
    }

    /// Result-bound UTF-8 authored spans; no reset/take state (#3252).
    fn render_with_provenance(&mut self) -> PyResult<(String, Vec<(usize, usize)>)> {
        self.render_result(true).map(|r| (r.0, r.1))
    }

    /// Full authored output and stable node addresses, independent of lazy planning.
    fn render_full_provenance(&mut self) -> PyResult<LazyRenderOutput> {
        self.render_result(true)
    }

    /// Full-page root proof and lazy proof remain independently typed.
    fn render_full_root_provenance(&mut self) -> PyResult<RootRenderOutput> {
        self.wake();
        let page = self.prepare_partial_page()?;
        let spans = page
            .rendered
            .authored
            .iter()
            .map(|r| (r.start, r.end))
            .collect();
        Ok((
            page.rendered.html,
            spans,
            page.rendered.origins,
            page.root_spans,
        ))
    }

    /// Prepare one full HTTP render without changing the delivered baseline.
    /// Python validates the composed page and calls `commit_authenticated_page`
    /// only after that validation succeeds. This slot is never serialized.
    fn prepare_authenticated_page(&mut self) -> PyResult<PreparedAuthenticatedPageOutput> {
        guard_panic("prepare_authenticated_page", || {
            self.wake();
            if !self.potential_authenticated_partial_root {
                return Err(pyo3::exceptions::PyRuntimeError::new_err(
                    "authenticated page mode is not enabled",
                ));
            }
            self.pending_partial_page = None;
            let page = self.prepare_partial_page()?;
            let html = page.rendered.html.clone();
            let spans = page
                .rendered
                .authored
                .iter()
                .map(|r| (r.start, r.end))
                .collect();
            let origins = page.rendered.origins.clone();
            let range = page.range;
            self.pending_partial_page = Some(page);
            Ok((html, spans, origins, range))
        })
    }

    /// Whether the pending page selected a page root rather than a rootless fragment.
    fn prepared_page_has_root(&self) -> bool {
        self.pending_partial_page.as_ref().is_some_and(|page| {
            page.vdom.attrs.contains_key("dj-root") || page.vdom.attrs.contains_key("dj-view")
        })
    }

    /// Root/model proof is separate from lazy-container authorization.
    fn prepared_page_root_spans(&self) -> PyResult<Vec<(usize, usize)>> {
        self.pending_partial_page
            .as_ref()
            .map(|page| page.root_spans.clone())
            .ok_or_else(|| {
                pyo3::exceptions::PyRuntimeError::new_err("no authenticated page is pending")
            })
    }

    /// Validate the final composed page against the prepared binding contract.
    fn validate_prepared_page(&mut self, html: &str, spans: Vec<(usize, usize)>) -> PyResult<()> {
        let page = self.pending_partial_page.as_mut().ok_or_else(|| {
            pyo3::exceptions::PyRuntimeError::new_err("no authenticated page is pending")
        })?;
        if page.owned_diff_version.is_some() {
            return Err(pyo3::exceptions::PyRuntimeError::new_err(
                "owned diff cannot be validated as an HTTP page",
            ));
        }
        let saved_counter = djust_vdom::get_id_counter();
        // A full HTTP response creates a fresh client document. Its root
        // starts at zero even when an older page of this session was cached.
        reset_id_counter();
        let root = djust_vdom::lazy_provenance::authenticated_live_root(html, &spans);
        djust_vdom::set_id_counter(saved_counter);
        let mut root = root.map_err(authenticated_root_error)?;
        if root.model_fields != page.fields || root.namespace != page.namespace {
            return Err(authenticated_root_error(
                djust_vdom::lazy_provenance::AuthenticatedRootError::InvalidProvenance,
            ));
        }
        if page.authenticated {
            authenticated_source_range(html, &root)?;
        }
        // Ordinary pages tolerate HTML5 normalization in their wrapper. The
        // delivered tree is the baseline; no template expression is rerun.
        // The framework's HTTP-only dj-view stamp remains outside diff state
        // when the prepared source did not itself own that attribute.
        if !page.vdom.attrs.contains_key("dj-view") {
            root.vdom.attrs.remove("dj-view");
        }
        page.vdom = root.vdom;
        Ok(())
    }

    /// Prepare a root diff without advancing the delivered baseline. Fresh
    /// keys and retained IDs are proof outputs, never component constructors.
    fn prepare_owned_diff(
        &mut self,
        previous_owned_ids: Vec<String>,
    ) -> PyResult<PreparedOwnedDiffOutput> {
        guard_panic("prepare_owned_diff", || {
            self.wake();
            self.pending_partial_page = None;
            if !self.potential_authenticated_partial_root {
                return Err(pyo3::exceptions::PyRuntimeError::new_err(
                    "owned diff requires authenticated root mode",
                ));
            }
            let previous: HashSet<_> = previous_owned_ids.iter().cloned().collect();
            if previous.len() != previous_owned_ids.len() {
                return Err(pyo3::exceptions::PyValueError::new_err(
                    "duplicate previous child ID",
                ));
            }
            let mut page = self.prepare_partial_page()?;
            self.require_incremental_root_namespace(page.namespace)?;
            let issued: Vec<_> = page
                .child_vdom_ids
                .iter()
                .map(|(key, _)| key.clone())
                .collect();
            let new_by_id: HashMap<_, _> = page
                .child_vdom_ids
                .iter()
                .map(|(key, id)| (id.clone(), key.clone()))
                .collect();
            if new_by_id.len() != page.child_vdom_ids.len() {
                return Err(pyo3::exceptions::PyValueError::new_err(
                    "duplicate child VDOM ID",
                ));
            }
            let (fresh, retained) = child_bindings::plan(
                self.last_vdom.as_ref(),
                &page.vdom,
                &new_by_id,
                &previous,
                &page.ignore_vdom_ids,
            )
            .map_err(pyo3::exceptions::PyValueError::new_err)?;
            if let Some(old) = &self.last_vdom {
                splice_ignore_subtrees(old, &mut page.vdom);
            }
            // The same accumulating-container splice the ordinary diff path does (#3647):
            // a `dj-update="append"` / `"prepend"` container keeps the rows the page shows.
            // Counted on the page, not the view, until `commit_owned_diff` accepts it.
            page.accumulate_dropped = splice_accumulating_subtrees(
                self.last_vdom.as_ref(),
                &mut page.vdom,
                &self.accumulate_ids,
            );
            let patches = if let Some(old) = &self.last_vdom {
                let patches = diff_in(old, &page.vdom, page.namespace);
                sync_ids(old, &mut page.vdom);
                Some(
                    serde_json::to_string(&patches)
                        .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?,
                )
            } else {
                None
            };
            let fresh = child_bindings::rekey(&page.vdom, fresh)
                .map_err(pyo3::exceptions::PyValueError::new_err)?;
            let retained = child_bindings::rekey(&page.vdom, retained)
                .map_err(pyo3::exceptions::PyValueError::new_err)?;
            let html = page.vdom.to_html_in(Some(page.namespace));
            cache_ignore_subtree_html_in(&mut page.vdom, page.namespace);
            let version = self.version + 1;
            page.owned_diff_version = Some(version);
            self.pending_partial_page = Some(page);
            Ok((html, patches, version, (fresh, retained, issued)))
        })
    }

    /// Commit only the exact prepared version after ownership reconciliation.
    fn commit_owned_diff(&mut self, expected_version: u64) -> PyResult<()> {
        guard_panic("commit_owned_diff", || {
            let page = self.pending_partial_page.take().ok_or_else(|| {
                pyo3::exceptions::PyRuntimeError::new_err("no owned diff is pending")
            })?;
            if page.owned_diff_version != Some(expected_version)
                || expected_version != self.version + 1
            {
                return Err(pyo3::exceptions::PyRuntimeError::new_err(
                    "owned diff version changed",
                ));
            }
            self.accumulate_dropped += page.accumulate_dropped;
            self.install_committed_page(
                page.vdom,
                page.namespace,
                page.fields,
                page.authenticated,
                expected_version,
            );
            Ok(())
        })
    }

    fn discard_authenticated_page(&mut self) {
        self.pending_partial_page = None;
    }

    fn commit_authenticated_page(&mut self) -> PyResult<(String, Option<String>, u64)> {
        guard_panic("commit_authenticated_page", || {
            let page = self.pending_partial_page.take().ok_or_else(|| {
                pyo3::exceptions::PyRuntimeError::new_err("no authenticated page is pending")
            })?;
            if page.owned_diff_version.is_some() {
                return Err(pyo3::exceptions::PyRuntimeError::new_err(
                    "owned diff requires ownership reconciliation",
                ));
            }
            // This is a new HTTP document, not a patch applied to the prior
            // browser DOM. Copying an old ignored subtree would contradict the
            // HTML just validated and delivered to that new document.
            let mut vdom = page.vdom;
            let html = vdom.to_html_in(Some(page.namespace));
            cache_ignore_subtree_html_in(&mut vdom, page.namespace);
            let version = self.version + 1;
            self.install_committed_page(
                vdom,
                page.namespace,
                page.fields,
                page.authenticated,
                version,
            );
            Ok((html, None, version))
        })
    }

    /// Automatic compiled-tree planning plus stable authored node addresses.
    fn render_lazy_html(&mut self) -> PyResult<LazyRenderOutput> {
        if self.potential_authenticated_partial_root {
            return self.render_result(true);
        }
        let context = Context::from_shared(self.state.clone());
        let track = needs_lazy_tree(
            &self.template_source,
            &self.template_dirs,
            &context,
            0,
            None,
            false,
        )?;
        self.render_result(track)
    }

    fn render_result(&mut self, track_provenance: bool) -> PyResult<LazyRenderOutput> {
        self.wake();
        self.pending_partial_page = None;
        let prime_requested = std::mem::take(&mut self.prime_page_root);
        let authenticate = self.potential_authenticated_partial_root;
        let result = guard_panic("render", || {
            if authenticate {
                let page = self.prepare_partial_page()?;
                let is_root = page.authenticated;
                let fields = page.fields;
                let (start, end) = page.range.unwrap_or((0, page.rendered.html.len()));
                let rendered = page.rendered;
                let spans = rendered
                    .authored
                    .iter()
                    .filter(|range| range.start < end && range.end > start)
                    .map(|range| (range.start.max(start) - start, range.end.min(end) - start))
                    .collect();
                let origins = rendered
                    .origins
                    .iter()
                    .filter(|(a, b, _, _)| *a < end && *b > start)
                    .map(|(a, b, source, identity)| {
                        (
                            a.max(&start) - start,
                            b.min(&end) - start,
                            source + a.max(&start) - a,
                            identity.clone(),
                        )
                    })
                    .collect();
                self.authenticated_partial_root = is_root;
                self.authenticated_model_fields = fields;
                self.node_html_cache.clear();
                self.node_child_cache.clear();
                self.last_html = None;
                self.text_node_index = None;
                return Ok((rendered.html[start..end].to_owned(), spans, origins));
            }
            // Invalidate partial render cache — render() bypasses the diff pipeline
            // so the cache would be stale for the next render_with_diff() call.
            self.node_html_cache = Vec::new();
            self.node_child_cache = Vec::new();
            self.last_html = None; // Invalidate text fast path cache
            self.text_node_index = None; // Invalidate text-region fast-path index
                                         // #4397 (`render_page_root`): before the first diff, keep this
                                         // render's per-node fragments for the baseline render to reuse.
                                         // There is no previous tree yet, so no fast path compares against
                                         // them.
            let prime = prime_requested
                && !track_provenance
                && self.last_vdom.is_none()
                && self.template_origin.is_none();

            // Get template from cache or parse and cache it (#2669: the ONE
            // generation-gated entry into `TEMPLATE_CACHE`).
            let template_arc = cached_template(&self.template_source)?;

            // ADR-029: install this view's render environment into the
            // thread-local cells for the duration of this render, restoring
            // the previous values on drop — applied at ALL THREE render
            // entries so the paths cannot drift (#1646).
            let _render_env = self.render_env.as_ref().map(RenderEnvGuard::install);

            let _bridge_memo = djust_core::context::BridgeFrameCacheGuard;
            let mut context = Context::from_shared(self.state.clone());
            context.set_guard_dynamic_recursive_partials(true);
            for key in &self.safe_keys {
                context.mark_safe(key.clone());
            }
            // #2686: namespace this instance's dj-if marker ids. No-op (empty)
            // for every render that did not opt in. Applied at ALL THREE render
            // entries, not just the component one, so the paths cannot drift.
            context.set_dj_if_id_namespace(self.dj_if_id_namespace.as_str());
            // Attach Py<PyAny> sidecar so `{{ model.attr }}` falls back
            // to `getattr` when `attr` isn't in the JSON-serialized state.
            if let Some(raw) = &self.raw_py_values {
                let cloned: HashMap<String, Py<PyAny>> = Python::attach(|py| {
                    raw.iter()
                        .map(|(k, v)| (k.clone(), v.clone_ref(py)))
                        .collect()
                });
                context.set_raw_py_objects(cloned);
            }
            self.apply_render_handles(&mut context);

            // Use template loader for {% include %} support
            let loader = FilesystemTemplateLoader::new(self.template_dirs.clone());
            let recording = self.begin_dj_model_recording();
            let rendered = if prime {
                if template_arc.uses_extends() {
                    template_arc.resolve_inheritance(&loader)?;
                }
                template_arc
                    .render_with_loader_collecting_children(&context, &loader)
                    .map(|rendered| {
                        self.node_html_cache = rendered.fragments;
                        self.node_child_cache = rendered.children;
                        (rendered.html, Vec::new(), Vec::new())
                    })
            } else if track_provenance {
                template_arc
                    .render_output_named_mut::<_, djust_templates::provenance::Rendered>(
                        &mut context,
                        &loader,
                        self.template_origin.as_deref(),
                    )
                    .map(|mut result| {
                        result.retain_live_authority();
                        let spans = result.authored.iter().map(|r| (r.start, r.end)).collect();
                        (result.html, spans, result.origins)
                    })
            } else {
                template_arc
                    .render_with_loader_named(&context, &loader, self.template_origin.as_deref())
                    .map(|html| (html, Vec::new(), Vec::new()))
            };
            let ok = rendered.is_ok();
            self.finish_dj_model_recording(recording, ok);
            if prime && ok {
                // The fragments match the state as of now: the next diff
                // renders only what a sync names as changed from here.
                self.changed_keys = Some(HashSet::new());
            } else {
                // No node cache kept, so no per-node record.
                self.node_html_cache.clear();
                self.node_child_cache.clear();
                self.node_binding_records.clear();
            }
            Ok(rendered?)
        });
        if result.is_ok() && !authenticate {
            self.authenticated_partial_root = false;
            self.authenticated_model_fields.clear();
        }
        result
    }

    /// Render and compute diff from last render
    /// Returns a tuple of (html, patches_json, version)
    ///
    /// The whole template render, HTML parse and VDOM diff run with this
    /// thread DETACHED from the interpreter (#3074), so on a GIL build other
    /// Python threads — other sessions' handlers, the event loop — run while
    /// this one renders. The body is [`Self::render_with_diff_detached`]: it
    /// holds no `Python<'py>` token, so every Python touch inside (the
    /// `raw_py_values` sidecar clone, `getattr` fallbacks, bridged tags and
    /// filters, `{% load %}`) re-attaches through `Python::attach`, and the
    /// compiler rejects anything `!Send` (`Bound`, `Python`) crossing the
    /// detach. The registry lookups those callbacks make take their locks
    /// only while attached (see `registry.rs` "Lock order"), so a detached
    /// render never waits for the GIL while holding a registry lock.
    ///
    /// The body carries its own `guard_panic` (the Rust tests call it
    /// directly); this one is the Python entry point's boundary, so a panic in
    /// the detach itself still surfaces as a containable exception.
    fn render_with_diff(&mut self, py: Python<'_>) -> PyResult<(String, Option<String>, u64)> {
        guard_panic("render_with_diff", move || {
            py.detach(|| self.render_with_diff_detached())
        })
    }

    /// Render and return patches as MessagePack bytes
    fn render_binary_diff(&mut self, py: Python) -> PyResult<(String, Option<Py<PyAny>>, u64)> {
        self.wake();
        self.pending_partial_page = None;
        let authenticate = self.potential_authenticated_partial_root;
        let result = guard_panic("render_binary_diff", || {
            if authenticate {
                let (html, patches, version) = self.render_authenticated_diff(true)?;
                return Ok((
                    html,
                    patches.map(|bytes| PyBytes::new(py, &bytes).into()),
                    version,
                ));
            }
            use std::time::Instant;

            let t_start = Instant::now();

            // Get template from cache or parse and cache it (#2669: the ONE
            // generation-gated entry into `TEMPLATE_CACHE`).
            let template_arc = cached_template(&self.template_source)?;

            // ADR-029: install this view's render environment into the
            // thread-local cells for the duration of this render, restoring
            // the previous values on drop — applied at ALL THREE render
            // entries so the paths cannot drift (#1646).
            let _render_env = self.render_env.as_ref().map(RenderEnvGuard::install);

            let _bridge_memo = djust_core::context::BridgeFrameCacheGuard;
            let mut context = Context::from_shared(self.state.clone());
            context.set_guard_dynamic_recursive_partials(true);
            for key in &self.safe_keys {
                context.mark_safe(key.clone());
            }
            // #2686: namespace this instance's dj-if marker ids. No-op (empty)
            // for every render that did not opt in. Applied at ALL THREE render
            // entries, not just the component one, so the paths cannot drift.
            context.set_dj_if_id_namespace(self.dj_if_id_namespace.as_str());
            // Attach Py<PyAny> sidecar so `{{ model.attr }}` falls back
            // to `getattr` when `attr` isn't in the JSON-serialized state.
            if let Some(raw) = &self.raw_py_values {
                let cloned: HashMap<String, Py<PyAny>> = Python::attach(|py| {
                    raw.iter()
                        .map(|(k, v)| (k.clone(), v.clone_ref(py)))
                        .collect()
                });
                context.set_raw_py_objects(cloned);
            }
            self.apply_render_handles(&mut context);

            // Phase 1: Template render (partial if cache available)
            let t_render_start = Instant::now();
            let loader = FilesystemTemplateLoader::new(self.template_dirs.clone());

            // Install the persistent per-item loop render cache (#1967) for this
            // render — same pattern as `render_with_diff` (mem::take to a local so
            // the guard's `&mut` is independent of the other self-field borrows,
            // prune + restore for persistence). Inert when disabled.
            let mut loop_cache = std::mem::take(&mut self.loop_render_cache);
            loop_cache.bind_template(&template_arc);
            loop_cache.begin_render();
            let recording = self.begin_dj_model_recording();
            // Taken for the reason `render_with_diff` gives.
            let old_node_cache = std::mem::take(&mut self.node_html_cache);
            let old_child_cache = std::mem::take(&mut self.node_child_cache);
            let html_result: Result<String, _> = {
                let _loop_guard = LoopCacheGuard::install(&mut loop_cache);
                if self.potential_authenticated_partial_root && self.template_origin.is_some() {
                    self.changed_keys = None;
                    self.node_html_cache.clear();
                    self.node_child_cache.clear();
                    template_arc.render_with_loader_named(
                        &context,
                        &loader,
                        self.template_origin.as_deref(),
                    )
                } else if !old_node_cache.is_empty()
                    && self.changed_keys.is_some()
                    && !template_arc.uses_extends()
                {
                    let changed = self.changed_keys.take().unwrap_or_default();
                    template_arc
                        .render_with_loader_partial_children(
                            &context,
                            &loader,
                            &changed,
                            &old_node_cache,
                            &old_child_cache,
                        )
                        .map(|rendered| {
                            self.node_html_cache = rendered.fragments;
                            self.node_child_cache = rendered.children;
                            rendered.html
                        })
                } else {
                    self.changed_keys = None;
                    template_arc
                        .render_with_loader_collecting_children(&context, &loader)
                        .map(|rendered| {
                            self.node_html_cache = rendered.fragments;
                            self.node_child_cache = rendered.children;
                            rendered.html
                        })
                }
            };
            self.finish_dj_model_recording(recording, html_result.is_ok());
            loop_cache.prune();
            // #1970: defer the loop-cache putback (the parse phase consumes the
            // manifest + parse cache, mirroring `render_with_diff`). Take the
            // manifest unconditionally so it can never leak across renders.
            let loop_parse_manifest = loop_cache.take_manifest();
            let reduced_html = match html_result {
                Ok(h) => h,
                Err(e) => {
                    self.loop_render_cache = loop_cache;
                    return Err(e.into());
                }
            };
            // Reconstruct the full html (placeholders expanded) for every consumer
            // except the parse-cache splice; identity when no placeholders.
            let has_loop_placeholders = loop_parse_manifest.iter().any(|m| m.placeholder);
            let html = if has_loop_placeholders {
                // Match ONLY this render's nonce-bearing sentinel tag (#1970).
                let sentinel_tag = djust_templates::loop_cache::placeholder_tag(loop_cache.nonce());
                // The per-node fragment cache holds this render's REDUCED
                // fragments; expand them too. A later PARTIAL render reuses
                // cached fragments verbatim but has no manifest for them, so a
                // placeholder left in the cache reached a full parse as a real
                // `<dj-pc-…>` element (and it skewed the fragment text map's
                // byte offsets, which assume fragments concatenate to the full
                // html). Fragments concatenate to `reduced_html`, so their
                // placeholders are the manifest's, in order.
                let open = format!("<{sentinel_tag} ");
                let mut ph_iter = loop_parse_manifest.iter().filter(|m| m.placeholder);
                for (i, frag) in self.node_html_cache.iter_mut().enumerate() {
                    if frag.contains(&open) {
                        *frag = Self::expand_loop_placeholders(frag, &mut ph_iter, &sentinel_tag);
                        // A wrapper's child fragments hold the same reduced
                        // placeholders; drop them rather than expand them
                        // apart from their parent (#4315). The entry would no
                        // longer match the expanded fragment anyway.
                        if let Some(entry) = self.node_child_cache.get_mut(i) {
                            *entry = None;
                        }
                    }
                }
                Self::reconstruct_full_loop_html(&reduced_html, &loop_parse_manifest, &sentinel_tag)
            } else {
                reduced_html.clone()
            };
            let render_ms = t_render_start.elapsed().as_secs_f64() * 1000.0;

            // Phase 2: HTML parse to VDOM
            // Try text-only fast path: mutate old VDOM in-place if only text changed.
            // Falls back to html5ever if structural changes detected.
            let t_parse_start = Instant::now();
            // dj-id collision defense (#1550 / #1552). See companion comment
            // in `render_with_diff` for the full rationale. Same fix:
            // advance the thread-local id counter past the highest id in
            // `last_vdom` so the next parse cannot reuse ids that already
            // appear in the surviving tree.
            if let Some(ref old_vdom) = self.last_vdom {
                if let Some(max_id) = djust_vdom::max_djust_id_in(old_vdom) {
                    djust_vdom::ensure_id_counter_at_least(max_id + 1);
                }
            }
            let is_continue = self.last_vdom.is_some();
            let counter_base = if is_continue {
                djust_vdom::get_id_counter()
            } else {
                0
            };
            // #1970 parse-cache splice on the structural / full-parse paths (the
            // text-only in-place path never sees placeholders — a reorder is
            // structural, so it bypasses the in-place update). Helper that parses
            // the reduced html + splices cached subtrees, with a full-parse
            // fallback; returns None to mean "fall back".
            let parse_full = |full_html: &str| -> PyResult<(VNode, Namespace)> {
                if is_continue {
                    djust_vdom::set_id_counter(counter_base);
                    parse_html_continue_with_namespace(full_html).map_err(|e| {
                        PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(e.to_string())
                    })
                } else {
                    parse_html_with_namespace(full_html).map_err(|e| {
                        PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(e.to_string())
                    })
                }
            };
            let parse_or_splice = |loop_cache: &mut djust_templates::loop_cache::LoopRenderCache|
             -> PyResult<(VNode, Namespace)> {
                    if has_loop_placeholders {
                        match Self::try_parse_cache_splice(
                            &reduced_html,
                            &loop_parse_manifest,
                            loop_cache,
                            counter_base,
                        ) {
                            Some(v) => Ok(v),
                            None => parse_full(&html),
                        }
                    } else {
                        let v = parse_full(&html)?;
                        Self::populate_parse_cache_from_manifest(&loop_parse_manifest, loop_cache);
                        Ok(v)
                    }
                };
            let mut fast_path = FAST_PATH_NONE;
            let (mut new_vdom, root_ns) = if let (Some(ref old_html), Some(_), Some(root_ns)) =
                (&self.last_html, &self.last_vdom, self.last_root_ns)
            {
                let old_html = old_html.clone();
                let mut vdom = self.last_vdom.take().unwrap();
                // Attempt the in-place text fast path on the FULL html FIRST, even
                // when the loop emitted `<dj-pc>` placeholders (#1970): a pure
                // content change still emits placeholders for the unchanged items,
                // but the in-place update compares full old vs full new html and
                // succeeds for a text-only delta — so we must take this path to stay
                // byte-identical (same NO-patch result) with the cache-OFF render.
                // Only a STRUCTURAL change (reorder/insert/remove) fails in-place and
                // falls through to the parse-cache splice. Still populate the parse
                // cache from the manifest so a future reorder hits even when this
                // render took the in-place path.
                if try_text_only_vdom_update_inplace(&mut vdom, &old_html, &html) {
                    // The whole-HTML text-only byte diff — the text-REGION
                    // mechanism, not the fragment one: no changed-fragment
                    // list or `fragment_text_map` is consulted here (#2532
                    // review; the first cut mislabelled this site).
                    fast_path = FAST_PATH_TEXT_REGION;
                    Self::populate_parse_cache_from_manifest(&loop_parse_manifest, &mut loop_cache);
                    (vdom, root_ns)
                } else {
                    // Structural change (or placeholders present) — splice / full parse.
                    self.last_vdom = Some(vdom);
                    parse_or_splice(&mut loop_cache)?
                }
            } else {
                parse_or_splice(&mut loop_cache)?
            };
            let parse_ms = t_parse_start.elapsed().as_secs_f64() * 1000.0;

            // #1970: restore the loop cache now that the parse phase is done.
            self.loop_render_cache = loop_cache;

            // Splice old VDOM subtrees for dj-update="ignore" nodes
            if let Some(old_vdom) = &self.last_vdom {
                splice_ignore_subtrees(old_vdom, &mut new_vdom);
            }
            self.accumulate_dropped += splice_accumulating_subtrees(
                self.last_vdom.as_ref(),
                &mut new_vdom,
                &self.accumulate_ids,
            );

            // Phase 3: VDOM diff
            let t_diff_start = Instant::now();
            let patches_bytes = if let Some(old_vdom) = &self.last_vdom {
                let patches = diff_in(old_vdom, &new_vdom, root_ns);
                sync_ids(old_vdom, &mut new_vdom);
                // `to_vec_named`, NOT `to_vec` (#2130). `Patch` is an internally
                // tagged enum, and rmp-serde's `to_vec` encodes those as a
                // POSITIONAL array — so `skip_serializing_if` on the interior `d`
                // dropped a slot and the bytes could not be read back at all
                // ("invalid length 2, expected 3 elements"). Every variant was
                // affected; it went unnoticed because nothing deserializes this
                // yet. `to_vec_named` emits a map, where an omitted optional is
                // simply an absent key. See the round-trip pins in
                // djust_vdom/tests/wire_protocol_snapshot.rs.
                if !patches.is_empty() {
                    let bytes = rmp_serde::to_vec_named(&patches).map_err(|e| {
                        PyErr::new::<pyo3::exceptions::PyValueError, _>(e.to_string())
                    })?;
                    Some(PyBytes::new(py, &bytes).into())
                } else {
                    let empty: Vec<djust_vdom::Patch> = Vec::new();
                    let bytes = rmp_serde::to_vec_named(&empty).map_err(|e| {
                        PyErr::new::<pyo3::exceptions::PyValueError, _>(e.to_string())
                    })?;
                    Some(PyBytes::new(py, &bytes).into())
                }
            } else {
                None
            };
            let diff_ms = t_diff_start.elapsed().as_secs_f64() * 1000.0;

            // Phase 4: HTML serialization
            let t_serial_start = Instant::now();
            let hydrated_html = new_vdom.to_html_in(Some(root_ns));
            let serialize_ms = t_serial_start.elapsed().as_secs_f64() * 1000.0;

            let total_ms = t_start.elapsed().as_secs_f64() * 1000.0;

            self.last_render_timing = Some(RenderTiming {
                render_ms,
                parse_ms,
                diff_ms,
                serialize_ms,
                total_ms,
                html_len: html.len(),
                fast_path,
            });

            cache_ignore_subtree_html_in(&mut new_vdom, root_ns);

            // Cache the rendered HTML for text-only fast path on next render
            self.last_html = Some(html);

            self.last_vdom = Some(new_vdom);
            self.last_root_ns = Some(root_ns);
            self.version += 1;
            self.epoch = next_epoch();
            // #2999: the tree may have changed shape; the fragment→text-node
            // map is rebuilt by the next full-parse render_with_diff.
            self.fragment_text_map = None;

            Ok((hydrated_html, patches_bytes, self.version))
        });
        if result.is_ok() && !authenticate {
            self.authenticated_partial_root = false;
            self.authenticated_model_fields.clear();
        }
        result
    }

    /// ADR-032 D3 — patch ONE bound component's subtree without a page render.
    ///
    /// `html` is the component's fresh render: the `<div data-component-id="…">`
    /// wrapper and its contents (`BoundComponent.render`). The unique element
    /// of `last_vdom` whose `data-component-id` equals `component_id` is
    /// diffed against it with every patch path prefixed by the node's path
    /// from the root, the new subtree is spliced in (ids carried forward by
    /// `sync_ids`, fresh ones continuing the counter past the tree's
    /// high-water mark — #1550/#1552), `version` is bumped and
    /// `state[component_id]` is set to the new HTML as a safe string so a
    /// later FULL render sees what the page shows. `last_html` is refreshed
    /// from the spliced tree so the text fast paths keep a true baseline, and
    /// the partial-render fragment cache is dropped (its `<html>` fragment
    /// still holds the old component markup).
    ///
    /// Returns the `render_with_diff` triple `(html, patches_json, version)`
    /// so the runtime emits the same `patch` frame it emits today, or `None`
    /// when the scoped path cannot be exact — no VDOM yet, the node missing
    /// or duplicated, the fragment not a single root carrying the id — and
    /// the caller takes the full path (D6: not an error).
    fn patch_component_subtree(
        &mut self,
        component_id: String,
        html: String,
    ) -> PyResult<Option<(String, String, u64)>> {
        self.patch_marked_subtree("data-component-id", component_id, html, true)
    }

    /// `patch_component_subtree` for a page region that is not a component
    /// (`djust.islands`): its wrapper carries `data-djust-island="name"`, so
    /// events inside it belong to the view.
    ///
    /// One frame may carry several islands. `same_frame` says that this patch
    /// joins the previous one's frame, so `version` stays: a client that
    /// checks the counter expects one step per frame.
    fn patch_island_subtree(
        &mut self,
        name: String,
        html: String,
        same_frame: bool,
    ) -> PyResult<Option<(String, String, u64)>> {
        self.patch_marked_subtree("data-djust-island", name, html, !same_frame)
    }

    /// Reset the view state
    fn reset(&mut self) {
        self.pending_partial_page = None;
        self.sleeping_vdom = None;
        self.last_vdom = None;
        self.last_root_ns = None;
        self.last_html = None;
        self.version = 0;
        self.epoch = next_epoch();
        self.node_html_cache = Vec::new();
        self.node_child_cache = Vec::new();
        self.changed_keys = None;
        self.fragment_text_map = None;
        self.text_node_index = None;
        // Reset ID counter so next render starts fresh
        reset_id_counter();
    }

    /// Drop the diff baseline (the rendered tree and the render caches built
    /// from it) but keep the version counter (``static_render``, #3626).
    ///
    /// Unlike ``reset`` the version is not restarted: the HTTP fallback and SSE
    /// stamp this counter on their frames and the client checks it is
    /// consecutive. The next ``render_with_diff`` has nothing to diff against,
    /// so it returns full HTML and no patches, as a first render does. The
    /// state is left alone (``retain_state_keys([])`` clears it).
    fn release_baseline(&mut self) {
        self.sleeping_vdom = None;
        self.last_vdom = None;
        self.last_root_ns = None;
        self.last_html = None;
        self.node_html_cache = Vec::new();
        self.node_child_cache = Vec::new();
        self.changed_keys = None;
        self.fragment_text_map = None;
        self.text_node_index = None;
    }

    /// Serialize the RustLiveView state to MessagePack bytes
    ///
    /// This enables efficient state persistence to Redis or other storage backends.
    /// Uses MessagePack for compact binary serialization (~30-40% smaller than JSON).
    /// Includes current timestamp for session age tracking.
    ///
    /// Returns: Python bytes object containing the serialized state with timestamp
    fn serialize_msgpack(&self, py: Python) -> PyResult<Py<PyAny>> {
        // Get current timestamp
        let ts = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs_f64();

        // Convert to serializable struct
        let serializable = SerializableViewState {
            template_source: self.template_source.to_string(),
            // Deref THEN clone: the wire carries a plain map, exactly as
            // before. Paid once per save, not once per render.
            state: self
                .state
                .iter()
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect(),
            last_vdom: self.tree().map(std::borrow::Cow::into_owned),
            version: self.version,
            timestamp: ts,
            authenticated_partial_root: self.authenticated_partial_root,
            authenticated_model_fields: self.authenticated_model_fields.clone(),
            potential_authenticated_partial_root: self.potential_authenticated_partial_root,
            template_origin: self.template_origin.clone(),
            authenticated_view_path: self.authenticated_view_path.clone(),
        };

        // Preserve the established five-element wire layout when there is no
        // partial-root metadata. Conservatively planned include/inheritance
        // views can also carry metadata even if no partial ultimately renders.
        let extended = serializable.authenticated_partial_root
            || !serializable.authenticated_model_fields.is_empty()
            || serializable.potential_authenticated_partial_root
            || serializable.template_origin.is_some()
            || serializable.authenticated_view_path.is_some();
        let bytes = if extended {
            rmp_serde::to_vec(&serializable)
        } else {
            rmp_serde::to_vec(&(
                &serializable.template_source,
                &serializable.state,
                &serializable.last_vdom,
                serializable.version,
                serializable.timestamp,
            ))
        }
        .map_err(|e| {
            PyErr::new::<pyo3::exceptions::PyValueError, _>(format!(
                "MessagePack serialization error: {e}"
            ))
        })?;
        Ok(PyBytes::new(py, &bytes).into())
    }

    /// Deserialize a RustLiveView from MessagePack bytes
    ///
    /// Reconstructs a complete RustLiveView instance from bytes previously
    /// serialized with serialize_msgpack().
    ///
    /// Args:
    ///     bytes: Python bytes object containing MessagePack data
    ///
    /// Returns: RustLiveView instance with restored state
    #[staticmethod]
    fn deserialize_msgpack(bytes: &[u8]) -> PyResult<Self> {
        let serializable: SerializableViewState = rmp_serde::from_slice(bytes).map_err(|e| {
            PyErr::new::<pyo3::exceptions::PyValueError, _>(format!(
                "MessagePack deserialization error: {e}"
            ))
        })?;

        // Convert back to RustLiveViewBackend
        // Note: template_dirs must be re-set after deserialization via set_template_dirs()
        Ok(Self {
            template_source: retained::shared_source(&serializable.template_source),
            authenticated_partial_root: serializable.authenticated_partial_root,
            authenticated_model_fields: serializable.authenticated_model_fields,
            potential_authenticated_partial_root: serializable.potential_authenticated_partial_root,
            template_origin: serializable.template_origin,
            authenticated_view_path: serializable.authenticated_view_path,
            pending_partial_page: None,
            state: std::sync::Arc::new(serializable.state.into_iter().collect()),
            last_vdom: serializable.last_vdom,
            last_root_ns: None, // Not serialized: the next render parses
            last_html: None,    // Transient cache — rebuilt on next render
            defer_html: false,
            html_deferred: false,
            version: serializable.version,
            epoch: next_epoch(),
            timestamp: serializable.timestamp,
            template_dirs: Vec::new(),
            safe_keys: HashSet::new(),
            last_render_timing: None,
            node_html_cache: Vec::new(),
            node_binding_records: Vec::new(),
            prime_page_root: false,
            last_dj_model_bindings: None,
            supplied_render: None,
            sleeping_vdom: None,
            idle_mark: None,
            dj_model_gate: None,
            node_child_cache: Vec::new(),
            changed_keys: None,
            fragment_text_map: None,
            text_node_index: None,
            // Transient (#3639): Python re-sets it on every sync.
            accumulate_ids: HashSet::new(),
            accumulate_dropped: 0,
            raw_py_values: None,
            render_handles: None,
            // Transient cache — not deserialized; rebuilt fresh, default-OFF
            // until the Python flag re-enables it post-restore (#1967).
            loop_render_cache: LoopRenderCache::new_state_tracked(false),
            // Transient (#2686): empty post-restore. The component render
            // entry re-sets it on every render, and a restored view that is
            // not a component namespaces nothing — same as before this field.
            dj_if_id_namespace: String::new(),
            // Transient (ADR-029): `_apply_render_env` re-captures it on the
            // next framework render post-restore.
            render_env: None,
        })
    }

    /// What this view holds between turns, in bytes per owner (#3998).
    ///
    /// Deterministic accounting from capacities and `size_of` (see
    /// `djust_core::retained`): the same view reports the same numbers on
    /// every machine, and they are a lower bound on what the allocator holds.
    /// Read-only. The parsed template is NOT here: it lives in the
    /// process-wide template cache, one copy per distinct source, shared by
    /// every view of that source. So is the source text: `template_source`
    /// is what THIS view owns of it (zero: the text is shared), and
    /// `shared_template_source` / `template_source_holders` say how large the
    /// one shared copy is and how many views read it. `raw_py_values` holds
    /// references to Python objects the view owns, counted on the Python side.
    ///
    /// `vdom` is `vdom_node_structs + vdom_tags + vdom_attrs + vdom_text +
    /// vdom_ids` (`vdom_nodes` and `vdom_text_nodes` are counts, not bytes);
    /// `total` is the sum of the owners (`template_source`, `state`, `vdom`,
    /// `last_html`, `node_html_cache`, `text_node_index`,
    /// `fragment_text_map`, `loop_render_cache`, `other`).
    fn retained_bytes(&self) -> HashMap<String, usize> {
        retained::report(self)
    }

    /// The stamp of the current diff baseline (see the ``epoch`` field).
    fn baseline_epoch(&self) -> u64 {
        self.epoch
    }

    /// Get per-phase timing from the last render_with_diff() call.
    /// Returns a dict with render_ms, parse_ms, diff_ms, serialize_ms, total_ms,
    /// html_len, and `fast_path` (#2532: 0.0 = full parse + diff, 1.0 = the
    /// fragment text fast path, 2.0 = the text-region fast path).
    fn get_render_timing(&self) -> Option<HashMap<String, f64>> {
        self.last_render_timing.as_ref().map(|t| {
            let mut m = HashMap::new();
            m.insert("render_ms".to_string(), t.render_ms);
            m.insert("parse_ms".to_string(), t.parse_ms);
            m.insert("diff_ms".to_string(), t.diff_ms);
            m.insert("serialize_ms".to_string(), t.serialize_ms);
            m.insert("total_ms".to_string(), t.total_ms);
            m.insert("html_len".to_string(), t.html_len as f64);
            m.insert("fast_path".to_string(), t.fast_path);
            m
        })
    }

    /// Leave the page HTML of the next `render_with_diff` calls unserialized
    /// when they produce patches (they return `""` and `html_deferred()` is
    /// true). For a caller that sends the patches and needs the page only on
    /// a later recovery, which reads it with `committed_html`.
    fn set_defer_html(&mut self, defer: bool) {
        self.defer_html = defer;
        if defer {
            // A render that does not reach the deferring paths (an owned
            // child diff) must not report an older render's deferral.
            self.html_deferred = false;
        }
    }

    /// Whether the last `render_with_diff` left its HTML unserialized.
    fn html_deferred(&self) -> bool {
        self.html_deferred
    }

    /// The HTML of the committed tree, as `render_with_diff` would have
    /// returned it, while the view is still at `version`; `None` once a later
    /// render, patch or reset has moved it on (or with no tree).
    fn committed_html(&self, py: Python<'_>, version: u64) -> PyResult<Option<String>> {
        guard_panic("committed_html", || {
            if self.version != version {
                return Ok(None);
            }
            let (Some(vdom), Some(root_ns)) = (self.tree(), self.last_root_ns) else {
                return Ok(None);
            };
            Ok(Some(py.detach(|| vdom.to_html_in(Some(root_ns)))))
        })
    }

    /// Get the timestamp when this view was last serialized
    ///
    /// Returns: Unix timestamp (seconds since epoch)
    fn get_timestamp(&self) -> f64 {
        self.timestamp
    }
}

// Non-Python entry points
impl RustLiveViewBackend {
    fn unpack(packed: &[u8]) -> Option<VNode> {
        rmp_serde::from_slice(packed).ok()
    }

    /// The committed tree, also of a sleeping view, which goes on sleeping.
    fn tree(&self) -> Option<std::borrow::Cow<'_, VNode>> {
        match &self.sleeping_vdom {
            Some(packed) => Self::unpack(packed).map(std::borrow::Cow::Owned),
            None => self.last_vdom.as_ref().map(std::borrow::Cow::Borrowed),
        }
    }

    /// Undo `sleep`. A tree that cannot be read back is treated as no
    /// baseline: the next render sends the whole page.
    fn wake(&mut self) {
        if let Some(packed) = self.sleeping_vdom.take() {
            self.last_vdom = Self::unpack(&packed);
            if self.last_vdom.is_none() {
                self.last_root_ns = None;
            }
        }
    }

    /// Bind the render-time handle overlay (#3936) in a scope above the state, so a read of a
    /// state model sees its floored handle and the state itself is untouched (no copy of the
    /// shared map). Keys are never marked safe here: `safe_keys` names the state values.
    /// Whether this template has a dj-model binding that only some renders
    /// emit (inside an `{% if %}`/`{% for %}`, a custom block tag, an include
    /// or a lazy site). Only then does a render record its bindings. Memoised
    /// per template source, directories and cache generation.
    fn has_conditional_dj_model_bindings(&mut self) -> bool {
        let generation = DJ_MODEL_CACHE_GENERATION.load(std::sync::atomic::Ordering::Relaxed);
        let source = (
            self.template_source.as_ptr() as usize,
            self.template_source.len(),
        );
        if let Some((seen_source, dirs, seen, answer)) = &self.dj_model_gate {
            if *seen == generation && *seen_source == source && *dirs == self.template_dirs {
                return *answer;
            }
        }
        // Every HTTP GET and socket mount builds a new view (and a GET a
        // second, throwaway one for the page shell), so the memo above is cold
        // on each request. With render caches on (DEBUG off) the walk is shared
        // through the split cache `writable_dj_model_fields(cache=True)` keeps:
        // the same walk of the same template and directories, cleared with this
        // generation. Otherwise each new view re-parsed the page and every
        // include site, each running its `{% load %}` hook (#4363).
        let shared = DJ_MODEL_GATE_SHARED.load(std::sync::atomic::Ordering::Relaxed);
        let key = (self.template_source.to_string(), self.template_dirs.clone());
        let hit = if shared {
            DJ_MODEL_FIELD_SPLIT_CACHE
                .get(&key)
                .map(|hit| hit.value().0.len() != hit.value().1.len())
        } else {
            None
        };
        let answer = match hit {
            Some(answer) => answer,
            None => {
                let loader = djust_templates::inheritance::FilesystemTemplateLoader::new(
                    self.template_dirs.clone(),
                );
                match djust_templates::extract_dj_model_field_split(
                    &self.template_source,
                    Some(&loader),
                ) {
                    Ok(split) => {
                        let answer = split.0.len() != split.1.len();
                        // A clear during the walk (a reload) moved the generation:
                        // this walk may be of the old templates, so it is not shared.
                        let current =
                            DJ_MODEL_CACHE_GENERATION.load(std::sync::atomic::Ordering::Relaxed);
                        if shared && current == generation {
                            if DJ_MODEL_FIELD_SPLIT_CACHE.len() >= DJ_MODEL_FIELDS_CACHE_MAX {
                                DJ_MODEL_FIELD_SPLIT_CACHE.clear();
                            }
                            DJ_MODEL_FIELD_SPLIT_CACHE.insert(key, split);
                        }
                        answer
                    }
                    // A template the static walk cannot read records (fail
                    // closed: the allowlist then holds only what the render
                    // emitted).
                    Err(_) => true,
                }
            }
        };
        self.dj_model_gate = Some((source, self.template_dirs.clone(), generation, answer));
        answer
    }

    /// Start recording the dj-model bindings this render emits from template
    /// text (`djust_templates::model_bindings`), or `None` when the template
    /// has no conditional binding. The previous render's per-node records are
    /// handed over for the nodes a partial render serves from its cache.
    fn begin_dj_model_recording(&mut self) -> DjModelRecording {
        let previous = std::mem::take(&mut self.node_binding_records);
        if !self.has_conditional_dj_model_bindings() {
            self.last_dj_model_bindings = None;
            // Still a frame of its own: a view rendered inside another view's
            // render adds nothing to the outer recording.
            return DjModelRecording::Paused(djust_templates::model_bindings::Pause::begin());
        }
        DjModelRecording::Recording(djust_templates::model_bindings::Recording::begin(previous))
    }

    /// Keep what a successful render recorded; a failed render keeps nothing,
    /// so the allowlist falls back to the unconditional bindings.
    fn finish_dj_model_recording(&mut self, recording: DjModelRecording, succeeded: bool) {
        let DjModelRecording::Recording(recording) = recording else {
            return;
        };
        if succeeded {
            let (fields, nodes) = recording.finish();
            self.last_dj_model_bindings = Some(fields);
            self.node_binding_records = nodes;
        } else {
            drop(recording);
            self.last_dj_model_bindings = None;
        }
    }

    fn apply_render_handles(&self, context: &mut Context) {
        if let Some(handles) = &self.render_handles {
            context.push();
            for (key, value) in handles {
                context.set(key.clone(), value.clone());
            }
        }
    }
    /// Render once and classify only the output and templates actually loaded.
    /// In particular, do not evaluate dynamic include expressions in a planner.
    fn prepare_partial_page(&self) -> PyResult<PreparedPartialPage> {
        use std::sync::atomic::Ordering;
        // A globally cached Template can already carry a resolved inheritance
        // tree, which would bypass our recording loader. Parse this private
        // handle so every parent selected for this render is observed.
        let template = Template::new(&self.template_source).map_err(span_aware_pyerr)?;
        let _render_env = self.render_env.as_ref().map(RenderEnvGuard::install);
        let _bridge_memo = djust_core::context::BridgeFrameCacheGuard;
        let mut context = Context::from_shared(self.state.clone());
        context.set_guard_dynamic_recursive_partials(true);
        for key in &self.safe_keys {
            context.mark_safe(key.clone());
        }
        context.set_dj_if_id_namespace(self.dj_if_id_namespace.as_str());
        if let Some(raw) = &self.raw_py_values {
            let cloned = Python::attach(|py| {
                raw.iter()
                    .map(|(k, v)| (k.clone(), v.clone_ref(py)))
                    .collect()
            });
            context.set_raw_py_objects(cloned);
        }
        self.apply_render_handles(&mut context);
        let possible = Arc::new(std::sync::atomic::AtomicBool::new(
            partial_def_may_contain_root(template.authored_nodes()),
        ));
        let loader = PartialRootRecordingLoader {
            inner: FilesystemTemplateLoader::new(self.template_dirs.clone()),
            possible_partial_root: possible.clone(),
        };
        let mut output: djust_templates::provenance::DualRendered = template
            .render_output_named_mut(&mut context, &loader, self.template_origin.as_deref())?;
        let issued_children = deferred_children::materialize(
            &mut output,
            possible.load(Ordering::Relaxed),
            if self.last_vdom.is_some() {
                self.last_root_ns
            } else {
                None
            },
        )?;
        output.normal.retain_live_authority();
        let cutoff = output.prefix.literal_blocked;
        let root_spans: Vec<_> = if cutoff || output.root_channel {
            output.prefix.html = output.normal.html.clone();
            output.prefix.retain_live_authority();
            output
                .prefix
                .authored
                .iter()
                .map(|r| (r.start, r.end))
                .collect()
        } else {
            // Both channels are identical before an unknown transform. Reuse
            // the liveness check instead of parsing the same projections twice.
            output
                .normal
                .authored
                .iter()
                .map(|r| (r.start, r.end))
                .collect()
        };
        let observed: Vec<_> = output.observed.iter().map(|r| (r.start, r.end)).collect();
        let rendered = output.normal;
        let spans: Vec<_> = rendered
            .authored
            .iter()
            .map(|range| (range.start, range.end))
            .collect();
        if let Some(old) = &self.last_vdom {
            if let Some(max) = djust_vdom::max_djust_id_in(old) {
                djust_vdom::ensure_id_counter_at_least(max + 1);
            }
        } else {
            reset_id_counter();
        }
        let candidate = djust_vdom::lazy_provenance::authenticated_live_root_with_children(
            &rendered.html,
            &root_spans,
            &issued_children,
        );
        if let Some(root) = candidate.as_ref().ok().filter(|_| cutoff) {
            // Observed source bytes can deny incomplete binding metadata, but
            // never grant it. In particular an opaque cutoff cannot silently
            // discard a later authored dj-model field.
            let actual =
                djust_vdom::lazy_provenance::authenticated_live_root(&rendered.html, &observed)
                    .map_err(authenticated_root_error)?;
            if actual.model_fields != root.model_fields {
                return Err(authenticated_root_error(
                    djust_vdom::lazy_provenance::AuthenticatedRootError::InvalidProvenance,
                ));
            }
        }
        // A dependency only makes partial roots *possible*. Once the loader has
        // seen the selected tree, ordinary page roots retain the established
        // HTML5 parsing behavior, including tolerated malformed markup. Do not
        // re-render: dynamic include operands may be stateful.
        if !possible.load(Ordering::Relaxed) {
            if let Ok(root) = candidate {
                return Ok(PreparedPartialPage {
                    accumulate_dropped: 0,
                    owned_diff_version: None,
                    child_vdom_ids: root.child_vdom_ids,
                    ignore_vdom_ids: root.ignore_vdom_ids,
                    root_spans,
                    rendered,
                    authenticated: false,
                    range: None,
                    fields: root.model_fields,
                    vdom: root.vdom,
                    namespace: root.namespace,
                });
            }
        }
        match candidate {
            Ok(mut root) => {
                let range = authenticated_source_range(&rendered.html, &root)?;
                if root.vdom.attrs.contains_key("dj-root")
                    && !root.vdom.attrs.contains_key("dj-view")
                {
                    if let Some(path) = &self.authenticated_view_path {
                        root.vdom.attrs.insert("dj-view".to_string(), path.clone());
                    }
                }
                Ok(PreparedPartialPage {
                    accumulate_dropped: 0,
                    owned_diff_version: None,
                    child_vdom_ids: root.child_vdom_ids,
                    ignore_vdom_ids: root.ignore_vdom_ids,
                    root_spans,
                    rendered,
                    authenticated: true,
                    range: Some(range),
                    fields: root.model_fields,
                    vdom: root.vdom,
                    namespace: root.namespace,
                })
            }
            Err(error) => {
                // A fragment may be emitted only if the actual HTML5 tree has
                // no page-root candidate, and no loaded partial could own one.
                let fields = djust_vdom::lazy_provenance::authenticated_fragment_model_fields(
                    &rendered.html,
                    &spans,
                )
                .map_err(|_| authenticated_root_error(error))?;
                // A data-controlled comment or raw-text opener must not
                // hide an authored root and turn its surrounding page into a
                // rootless fragment whose shell bindings are authorized.
                let projected_root =
                    rendered.literal_blocked
                        || rendered.literal_only.is_none()
                        || rendered.blank_only.is_none()
                        || [&rendered.literal_only, &rendered.blank_only]
                            .into_iter()
                            .flatten()
                            .any(|projection| {
                                !projection.is_empty()
                            && djust_vdom::lazy_provenance::authenticated_fragment_model_fields(
                                projection, &[(0, projection.len())],
                            ).is_err()
                            });
                if possible.load(Ordering::Relaxed) || projected_root {
                    return Err(authenticated_root_error(
                        djust_vdom::lazy_provenance::AuthenticatedRootError::MissingOrAmbiguous,
                    ));
                }
                let vdom = if self.last_vdom.is_some() {
                    parse_html_continue_with_namespace(&rendered.html)
                } else {
                    parse_html_with_namespace(&rendered.html)
                }
                .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(e.to_string()))?;
                Ok(PreparedPartialPage {
                    accumulate_dropped: 0,
                    owned_diff_version: None,
                    child_vdom_ids: Vec::new(),
                    ignore_vdom_ids: HashSet::new(),
                    root_spans,
                    rendered,
                    authenticated: false,
                    range: None,
                    fields,
                    vdom: vdom.0,
                    namespace: vdom.1,
                })
            }
        }
    }

    /// A namespace change cannot be represented by local-name VDOM patches.
    /// Fresh HTTP documents bypass this guard and establish their own tree.
    fn require_incremental_root_namespace(&self, namespace: Namespace) -> PyResult<()> {
        if self.last_vdom.is_some() && self.last_root_ns.is_some_and(|old| old != namespace) {
            return Err(root_namespace_change_error());
        }
        Ok(())
    }

    /// Commit the exact prepared VDOM only after all validation and encoding.
    fn commit_partial_page(
        &mut self,
        page: PreparedPartialPage,
        binary: bool,
    ) -> PyResult<(String, Option<Vec<u8>>, u64)> {
        if page.owned_diff_version.is_some() {
            return Err(pyo3::exceptions::PyRuntimeError::new_err(
                "owned diff requires ownership reconciliation",
            ));
        }
        self.require_incremental_root_namespace(page.namespace)?;
        let authenticated = page.authenticated;
        let (mut vdom, namespace, fields) = (page.vdom, page.namespace, page.fields);
        if let Some(old) = &self.last_vdom {
            splice_ignore_subtrees(old, &mut vdom);
        }
        // As on the ordinary diff path (#3647); this IS the commit, so the view counts it.
        self.accumulate_dropped +=
            splice_accumulating_subtrees(self.last_vdom.as_ref(), &mut vdom, &self.accumulate_ids);
        let mut changed = false;
        let patches = if let Some(old) = &self.last_vdom {
            let patches = diff_in(old, &vdom, namespace);
            sync_ids(old, &mut vdom);
            changed = !patches.is_empty();
            Some(if binary {
                rmp_serde::to_vec_named(&patches)
                    .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?
            } else {
                serde_json::to_vec(&patches)
                    .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?
            })
        } else {
            None
        };
        // As on the ordinary path: a caller that sends only the patches
        // (`set_defer_html`) has the page serialized later, on request.
        self.html_deferred = self.defer_html && !binary && changed;
        let html = if self.html_deferred {
            String::new()
        } else {
            vdom.to_html_in(Some(namespace))
        };
        cache_ignore_subtree_html_in(&mut vdom, namespace);
        self.install_committed_page(vdom, namespace, fields, authenticated, self.version + 1);
        Ok((html, patches, self.version))
    }

    fn install_committed_page(
        &mut self,
        vdom: VNode,
        namespace: Namespace,
        fields: Vec<String>,
        authenticated: bool,
        version: u64,
    ) {
        self.last_vdom = Some(vdom);
        self.last_root_ns = Some(namespace);
        self.authenticated_model_fields = fields;
        self.authenticated_partial_root = authenticated;
        self.last_html = None;
        self.node_html_cache.clear();
        self.node_child_cache.clear();
        self.fragment_text_map = None;
        self.text_node_index = None;
        self.changed_keys = None;
        self.loop_render_cache.clear();
        self.version = version;
        self.epoch = next_epoch();
    }

    fn render_authenticated_diff(
        &mut self,
        binary: bool,
    ) -> PyResult<(String, Option<Vec<u8>>, u64)> {
        let page = self.prepare_partial_page()?;
        self.commit_partial_page(page, binary)
    }

    /// Body of [`render_with_diff`](Self::render_with_diff), callable with
    /// or without the interpreter attached (the Rust tests call it
    /// directly). Returns (html, patches_json, version).
    fn render_with_diff_detached(&mut self) -> PyResult<(String, Option<String>, u64)> {
        self.wake();
        self.pending_partial_page = None;
        self.html_deferred = false;
        let authenticate = self.potential_authenticated_partial_root;
        let supplied = self.supplied_render.take();
        let result = guard_panic("render_with_diff", || {
            if authenticate {
                let (html, patches, version) = self.render_authenticated_diff(false)?;
                let patches = patches.map(|bytes| String::from_utf8(bytes).expect("JSON is UTF-8"));
                return Ok((html, patches, version));
            }
            use std::time::Instant;

            let t_start = Instant::now();

            // Get template from cache or parse and cache it (#2669: the ONE
            // generation-gated entry into `TEMPLATE_CACHE`).
            let template_arc = cached_template(&self.template_source)?;

            // ADR-029: install this view's render environment into the
            // thread-local cells for the duration of this render, restoring
            // the previous values on drop — applied at ALL THREE render
            // entries so the paths cannot drift (#1646).
            let _render_env = self.render_env.as_ref().map(RenderEnvGuard::install);

            let _bridge_memo = djust_core::context::BridgeFrameCacheGuard;
            let mut context = Context::from_shared(self.state.clone());
            context.set_guard_dynamic_recursive_partials(true);
            for key in &self.safe_keys {
                context.mark_safe(key.clone());
            }
            // #2686: namespace this instance's dj-if marker ids. No-op (empty)
            // for every render that did not opt in. Applied at ALL THREE render
            // entries, not just the component one, so the paths cannot drift.
            context.set_dj_if_id_namespace(self.dj_if_id_namespace.as_str());
            // Attach Py<PyAny> sidecar so `{{ model.attr }}` falls back
            // to `getattr` when `attr` isn't in the JSON-serialized state.
            if let Some(raw) = &self.raw_py_values {
                let cloned: HashMap<String, Py<PyAny>> = Python::attach(|py| {
                    raw.iter()
                        .map(|(k, v)| (k.clone(), v.clone_ref(py)))
                        .collect()
                });
                context.set_raw_py_objects(cloned);
            }
            self.apply_render_handles(&mut context);

            // Phase 1: Template render (partial if cache available)
            let t_render_start = Instant::now();
            let loader = FilesystemTemplateLoader::new(self.template_dirs.clone());

            // Resolve {% extends %} inheritance once (cached on Template via OnceLock)
            if template_arc.uses_extends() {
                template_arc.resolve_inheritance(&loader)?;
            }

            // Track old fragments for text-fast-path comparison
            //
            // Taken, not copied: a render that fails (or panics) must leave
            // no fragments behind. The next event names only its own changed
            // keys, so a fragment kept from before the failure would show the
            // failed event's variables at their old value for good.
            let old_node_cache = std::mem::take(&mut self.node_html_cache);
            let old_child_cache = std::mem::take(&mut self.node_child_cache);

            // Install the persistent per-item loop render cache (#1967) for the
            // duration of this render. We `mem::take` it out of `self` to a local
            // so the `LoopCacheGuard` holds a stable `&mut` independent of the
            // other `self`-field borrows the render path uses, then put it back.
            // When the cache is disabled the guard + thread-local lookups are
            // effectively inert (the For-node path checks `is_enabled` and skips),
            // so this is byte-identical to the pre-#1967 path.
            let mut loop_cache = std::mem::take(&mut self.loop_render_cache);
            loop_cache.bind_template(&template_arc);
            loop_cache.begin_render();
            let recording = supplied.is_none().then(|| self.begin_dj_model_recording());
            let render_result: Result<(String, Vec<usize>), _> = if let Some(shared) = supplied {
                // The template was rendered by another view (`supply_render`).
                // This view's cached fragments are of an older render.
                self.changed_keys = None;
                self.node_html_cache.clear();
                self.node_child_cache.clear();
                self.fragment_text_map = None;
                self.last_dj_model_bindings = shared.dj_model_bindings;
                Ok((shared.html, vec![]))
            } else {
                let _loop_guard = LoopCacheGuard::install(&mut loop_cache);
                if self.potential_authenticated_partial_root && self.template_origin.is_some() {
                    self.changed_keys = None;
                    self.node_html_cache.clear();
                    self.node_child_cache.clear();
                    template_arc
                        .render_with_loader_named(
                            &context,
                            &loader,
                            self.template_origin.as_deref(),
                        )
                        .map(|html| (html, vec![]))
                } else if !old_node_cache.is_empty() && self.changed_keys.is_some() {
                    // Partial render: only re-render nodes whose deps changed
                    let changed = self.changed_keys.take().unwrap_or_default();
                    template_arc
                        .render_with_loader_partial_children(
                            &context,
                            &loader,
                            &changed,
                            &old_node_cache,
                            &old_child_cache,
                        )
                        .map(|rendered| {
                            self.node_html_cache = rendered.fragments;
                            self.node_child_cache = rendered.children;
                            (rendered.html, rendered.changed)
                        })
                } else {
                    // Full render: first render or no change info
                    self.changed_keys = None;
                    template_arc
                        .render_with_loader_collecting_children(&context, &loader)
                        .map(|rendered| {
                            self.node_html_cache = rendered.fragments;
                            self.node_child_cache = rendered.children;
                            (rendered.html, vec![])
                        })
                }
            };
            if let Some(recording) = recording {
                self.finish_dj_model_recording(recording, render_result.is_ok());
            }
            // Prune stale entries (keep only hashes seen this render). NOTE: we do
            // NOT put `loop_cache` back on `self` yet — the parse phase below
            // consumes the #1970 per-render manifest and may populate the parse
            // cache (`insert_parsed`) for freshly-parsed items, so `loop_cache`
            // stays a live local through the parse phase and is restored afterwards.
            loop_cache.prune();
            // Take the per-render item manifest (#1970). Empty unless the loop
            // render cache is enabled AND the loop body is cacheable AND items were
            // foster-safe. Consumed by the parse-cache splice in the full-parse
            // block below. Taken UNCONDITIONALLY here so a stale manifest can never
            // leak into the next render regardless of which parse path fires.
            let loop_parse_manifest = loop_cache.take_manifest();
            let (reduced_html, changed_indices) = match render_result {
                Ok(v) => v,
                Err(e) => {
                    // Restore the cache before propagating so `self` is never left
                    // without its loop cache.
                    self.loop_render_cache = loop_cache;
                    return Err(e.into());
                }
            };
            let render_ms = t_render_start.elapsed().as_secs_f64() * 1000.0;

            // #1970: when the parse cache emitted `<dj-pc>` placeholders for
            // cache-HIT items, `reduced_html` is the SHORT form html5ever will
            // parse cheaply. Reconstruct the FULL html (placeholders expanded to
            // their item HTML, from the manifest) for every existing consumer
            // (`last_html`, the fast paths, the full-parse fallback, `html_len`).
            // When there were no placeholders this is a cheap identity (the reduced
            // html IS the full html). The parse-cache splice path below is the ONLY
            // consumer of `reduced_html`.
            let has_loop_placeholders = loop_parse_manifest.iter().any(|m| m.placeholder);
            let html = if has_loop_placeholders {
                // Match ONLY this render's nonce-bearing sentinel tag (#1970).
                let sentinel_tag = djust_templates::loop_cache::placeholder_tag(loop_cache.nonce());
                // The per-node fragment cache holds this render's REDUCED
                // fragments; expand them too. A later PARTIAL render reuses
                // cached fragments verbatim but has no manifest for them, so a
                // placeholder left in the cache reached a full parse as a real
                // `<dj-pc-…>` element (and it skewed the fragment text map's
                // byte offsets, which assume fragments concatenate to the full
                // html). Fragments concatenate to `reduced_html`, so their
                // placeholders are the manifest's, in order.
                let open = format!("<{sentinel_tag} ");
                let mut ph_iter = loop_parse_manifest.iter().filter(|m| m.placeholder);
                for (i, frag) in self.node_html_cache.iter_mut().enumerate() {
                    if frag.contains(&open) {
                        *frag = Self::expand_loop_placeholders(frag, &mut ph_iter, &sentinel_tag);
                        // A wrapper's child fragments hold the same reduced
                        // placeholders; drop them rather than expand them
                        // apart from their parent (#4315). The entry would no
                        // longer match the expanded fragment anyway.
                        if let Some(entry) = self.node_child_cache.get_mut(i) {
                            *entry = None;
                        }
                    }
                }
                Self::reconstruct_full_loop_html(&reduced_html, &loop_parse_manifest, &sentinel_tag)
            } else {
                reduced_html.clone()
            };

            // Phase 2: HTML parse to VDOM
            // Text-fast-path: if ALL changed fragments are plain text (no HTML tags),
            // skip html5ever + diff entirely and produce SetText patches directly.
            let t_parse_start = Instant::now();
            // The parse-skipping paths below read text out of the HTML with
            // HTML-content rules, so they run only under an HTML root (the
            // text-region index is never built under another one).
            let html_root = self.last_vdom.is_some() && self.last_root_ns == Some(Namespace::Html);
            let text_fast_path = if !changed_indices.is_empty() && html_root {
                // Check if all changed fragments are plain text
                let mut all_text = true;
                let mut text_changes: Vec<(usize, String, String)> = Vec::new();
                for &idx in &changed_indices {
                    let old_frag = old_node_cache.get(idx).map(|s| s.as_str()).unwrap_or("");
                    let new_frag = self
                        .node_html_cache
                        .get(idx)
                        .map(|s| s.as_str())
                        .unwrap_or("");
                    if old_frag != new_frag {
                        // Check if both fragments are plain text (no HTML tags)
                        if old_frag.contains('<') || new_frag.contains('<') {
                            all_text = false;
                            break;
                        }
                        text_changes.push((idx, old_frag.to_string(), new_frag.to_string()));
                    }
                }
                if all_text && !text_changes.is_empty() {
                    // Build the fragment→text-node map lazily (#3013): only a
                    // text fast path needs it, so it is built here, from the
                    // PREVIOUS render's fragments and tree, rather than after
                    // every full parse. `old_node_cache` is exactly the
                    // fragment list the eager build used to see (it concatenates
                    // to `last_html`, which `last_vdom` was parsed from), so
                    // the map is the one the eager build produced.
                    if self.fragment_text_map.is_none() && !old_node_cache.is_empty() {
                        if let (Some(ref vdom), Some(ref full_html)) =
                            (&self.last_vdom, &self.last_html)
                        {
                            self.fragment_text_map =
                                Some(build_fragment_text_map(&old_node_cache, vdom, full_html));
                        }
                    }
                    // Use the fragment text map to produce patches directly.
                    // First verify all fragments have mappings, then apply.
                    if let Some(ref frag_map) = self.fragment_text_map {
                        // #2999: a text node that would become — or was —
                        // whitespace-only is dropped or collapsed to `" "` by
                        // a full parse depending on its neighbours, so its
                        // node may not exist (or may not be where the map
                        // says); let the full parse handle it. And never emit
                        // a SetText whose target isn't a text node in the
                        // current VDOM: the map could be stale, and a patch
                        // the server's own tree didn't take would leave the
                        // server rendering old content forever.
                        //
                        // A fragment is raw HTML, while the VDOM text node
                        // (and the client's `textContent`) holds DECODED
                        // text: `&amp;` must reach the patch as `&` (#2898).
                        // `text_node_value` decodes (or not, inside
                        // script/style) and returns None for anything it
                        // can't decode exactly as the parser would.
                        let decoded: Option<Vec<String>> = text_changes
                            .iter()
                            .map(|(idx, old_raw, new_raw)| {
                                let (path, _) = frag_map.get(idx)?;
                                let vdom = self.last_vdom.as_ref()?;
                                let node = get_vdom_node(vdom, path)?;
                                if !node.is_text() {
                                    return None;
                                }
                                if text_change_needs_parse(old_raw, new_raw) {
                                    return None;
                                }
                                let old_text = text_node_value(vdom, path, old_raw)?;
                                let new_text = text_node_value(vdom, path, new_raw)?;
                                if is_html_whitespace_only(&old_text)
                                    || is_html_whitespace_only(&new_text)
                                    || node.text.as_deref() != Some(old_text.as_str())
                                {
                                    return None;
                                }
                                Some(new_text)
                            })
                            .collect();
                        if let Some(decoded) = decoded {
                            let mut vdom = self.last_vdom.take().unwrap();
                            let mut patches = Vec::new();
                            for ((idx, _old_raw, _new_raw), new_text) in
                                text_changes.iter().zip(decoded.iter())
                            {
                                let (path, djust_id) = frag_map.get(idx).unwrap();
                                if let Some(node) = get_vdom_node_mut(&mut vdom, path) {
                                    node.text = Some(new_text.clone().into());
                                    node.cached_html = None;
                                }
                                let d = if djust_id.is_empty() {
                                    None
                                } else {
                                    Some(djust_id.clone())
                                };
                                patches.push(djust_vdom::set_text_patch(
                                    &vdom,
                                    path.clone(),
                                    d,
                                    new_text.clone(),
                                ));
                            }
                            Some((vdom, patches))
                        } else {
                            None
                        }
                    } else {
                        None
                    }
                } else {
                    None
                }
            } else {
                None
            };

            // Text-region fast path: if text-fast-path can't fire (because
            // changed fragments contain tags), maybe the diff between the
            // FULL old and new HTML is still a single text span. Common for
            // a value change inside a `{% for %}` loop body — the whole
            // loop re-renders, but the actual byte diff is tiny.
            // Borrow-split trick: take the index out so we can pass it mutably
            // while also borrowing self.last_vdom / self.last_html. Replaced
            // at the end of this block regardless of hit/miss.
            let text_region_plan: Option<TextRegionPlan> = if text_fast_path.is_none() {
                if let (Some(old_vdom), Some(old_html), Some(mut index)) = (
                    self.last_vdom.as_ref(),
                    self.last_html.as_ref(),
                    self.text_node_index.take(),
                ) {
                    let result = try_text_region_fast_path(old_html, &html, old_vdom, &mut index)
                        .or_else(|| {
                            // #4325: several text nodes changed (e.g. two
                            // cells of one re-rendered row).
                            try_multi_text_region_fast_path(old_html, &html, old_vdom, &mut index)
                        });
                    self.text_node_index = Some(index);
                    result
                } else {
                    None
                }
            } else {
                None
            };
            // #4325 C1: the plan was validated against the borrowed tree;
            // apply it to `last_vdom` itself instead of patching a clone of
            // the whole tree (and dropping the old one afterwards). The
            // patches are serialized BEFORE the tree is taken, and nothing on
            // this path returns early: any refusal (a serialization error, an
            // apply that finds a non-text node) leaves `last_vdom` in place
            // and falls back to the full parse, which also restores
            // `loop_render_cache` and rebuilds the index the plan shifted.
            let text_region_fast_path: Option<(VNode, String)> = match text_region_plan {
                Some(plan) => {
                    let patches_json = if plan.patches.is_empty() {
                        Some("[]".to_string())
                    } else {
                        serde_json::to_string(&plan.patches).ok()
                    };
                    match (patches_json, self.last_vdom.take()) {
                        (Some(json), Some(mut vdom)) => {
                            if apply_text_region_edits(&mut vdom, &plan.edits) {
                                Some((vdom, json))
                            } else {
                                self.last_vdom = Some(vdom);
                                self.text_node_index = None;
                                None
                            }
                        }
                        (_, vdom) => {
                            self.last_vdom = vdom;
                            self.text_node_index = None;
                            None
                        }
                    }
                }
                None => None,
            };

            let mut took_full_parse = false;
            // Which parse-skipping path fired, for `RenderTiming::fast_path` (#2532).
            let fast_path: f64;
            // The fast paths run only under an HTML root; a full parse
            // reports the root's namespace.
            let mut root_ns = Namespace::Html;
            let (mut new_vdom, patches, parse_ms, diff_ms) = if let Some((vdom, text_patches)) =
                text_fast_path
            {
                fast_path = FAST_PATH_FRAGMENT;
                let parse_ms = t_parse_start.elapsed().as_secs_f64() * 1000.0;
                let patches_json = if text_patches.is_empty() {
                    Some("[]".to_string())
                } else {
                    Some(serde_json::to_string(&text_patches).map_err(|e| {
                        PyErr::new::<pyo3::exceptions::PyValueError, _>(e.to_string())
                    })?)
                };
                // The original text-fast-path mutates VDOM text nodes but
                // doesn't know about our byte-position index — invalidate
                // it so the NEXT render rebuilds rather than silently
                // relying on the content-equality safety net in
                // try_text_region_fast_path to catch stale offsets.
                self.text_node_index = None;
                (vdom, patches_json, parse_ms, 0.0)
            } else if let Some((vdom, patches_json)) = text_region_fast_path {
                fast_path = FAST_PATH_TEXT_REGION;
                let parse_ms = t_parse_start.elapsed().as_secs_f64() * 1000.0;
                (vdom, Some(patches_json), parse_ms, 0.0)
            } else {
                took_full_parse = true;
                fast_path = FAST_PATH_NONE;
                // dj-id collision defense (#1550 / #1552). Before
                // `parse_html_continue` generates fresh ids for the new
                // tree, advance the thread-local id counter past the
                // highest id present in `last_vdom`. Without this, when
                // the view's `last_vdom` was generated on a different
                // thread (worker-pool handoff) OR was restored from a
                // msgpack roundtrip on a thread whose counter is at a
                // lower value than the saved tree's ids, the new tree's
                // freshly-generated ids overlap with surviving old-tree
                // ids. The resulting `InsertSubtree.html` then carries
                // dj-ids that collide with siblings the diff plans to
                // remove via `RemoveChild(child_d=...)`, and the
                // client's `:scope > [dj-id=N]` querySelector returns
                // the wrong (newer) element — the subtree-doubling
                // symptom reported in #1552 (and the simpler "branch
                // doesn't swap" symptom in #1550 when ids 1..k overlap
                // with sibling counts).
                if let Some(ref old_vdom) = self.last_vdom {
                    if let Some(max_id) = djust_vdom::max_djust_id_in(old_vdom) {
                        djust_vdom::ensure_id_counter_at_least(max_id + 1);
                    }
                }
                // The id-counter base the FULL parse would assign from: 0 for
                // an initial `parse_html` (which resets), or the current counter
                // value for a continuing `parse_html_continue` (already advanced
                // past the old tree's max ids by the #1550/#1552 bump above).
                // The #1970 splice re-walks the assembled tree from this base so
                // its dj-ids are byte-identical to the full parse.
                let is_continue = self.last_vdom.is_some();
                let counter_base = if is_continue {
                    djust_vdom::get_id_counter()
                } else {
                    0
                };

                // #1970 parse-cache splice: when the render emitted `<dj-pc>`
                // placeholders for cache-HIT items, parse the SHORT reduced html
                // (cheap), then splice the cached parsed subtrees back in and
                // re-walk dj-ids. A reorder of unchanged items reduces almost
                // the entire item markup to tiny placeholders, so html5ever
                // parses a fraction of the bytes. Any anomaly (a cache miss for
                // a placeholder hash, foster-parenting having relocated a
                // placeholder so the found-count disagrees, or a residual
                // placeholder) makes `try_parse_cache_splice` return None and we
                // fall back to a full parse of the (full) html — always correct.
                let (mut new_vdom, parsed_ns) = if has_loop_placeholders {
                    match Self::try_parse_cache_splice(
                        &reduced_html,
                        &loop_parse_manifest,
                        &mut loop_cache,
                        counter_base,
                    ) {
                        Some(v) => v,
                        None => {
                            // Fallback: full parse of the full html (correct,
                            // no parse win for this render). Re-establish the
                            // counter base the full parse expects.
                            if is_continue {
                                djust_vdom::set_id_counter(counter_base);
                                parse_html_continue_with_namespace(&html).map_err(|e| {
                                    PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(e.to_string())
                                })?
                            } else {
                                parse_html_with_namespace(&html).map_err(|e| {
                                    PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(e.to_string())
                                })?
                            }
                        }
                    }
                } else {
                    // No placeholders → ordinary full parse (byte-identical to
                    // pre-#1970). Still populate the parse cache for eligible
                    // items recorded in the manifest (all parse-MISSes on this
                    // render) so a FUTURE reorder can hit. Population parses each
                    // miss item's fragment once (the changed items only).
                    let v = if is_continue {
                        parse_html_continue_with_namespace(&html).map_err(|e| {
                            PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(e.to_string())
                        })?
                    } else {
                        parse_html_with_namespace(&html).map_err(|e| {
                            PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(e.to_string())
                        })?
                    };
                    Self::populate_parse_cache_from_manifest(&loop_parse_manifest, &mut loop_cache);
                    v
                };
                root_ns = parsed_ns;
                let parse_ms = t_parse_start.elapsed().as_secs_f64() * 1000.0;

                // Splice ignore subtrees
                if let Some(old_vdom) = &self.last_vdom {
                    splice_ignore_subtrees(old_vdom, &mut new_vdom);
                }
                self.accumulate_dropped += splice_accumulating_subtrees(
                    self.last_vdom.as_ref(),
                    &mut new_vdom,
                    &self.accumulate_ids,
                );

                // VDOM diff
                let t_diff_start = Instant::now();
                let patches = if let Some(old_vdom) = &self.last_vdom {
                    let patches = diff_in(old_vdom, &new_vdom, root_ns);
                    sync_ids(old_vdom, &mut new_vdom);
                    if !patches.is_empty() {
                        Some(serde_json::to_string(&patches).map_err(|e| {
                            PyErr::new::<pyo3::exceptions::PyValueError, _>(e.to_string())
                        })?)
                    } else {
                        Some("[]".to_string())
                    }
                } else {
                    None
                };
                let diff_ms = t_diff_start.elapsed().as_secs_f64() * 1000.0;
                (new_vdom, patches, parse_ms, diff_ms)
            };

            // #1970: restore the loop render+parse cache to `self` so it persists to
            // the next render (persistence is what gives a reorder its O(changed)
            // win). The parse phase above used `loop_cache` as a live local to read
            // the parse cache (splice) and populate it (miss items); put it back now.
            self.loop_render_cache = loop_cache;

            // Phase 4: HTML serialization, unless the caller sends only the
            // patches (`set_defer_html`) and this render produced some: the
            // committed tree serializes later, on request (`committed_html`).
            let t_serial_start = Instant::now();
            // `patches` is `None` only for a first render (no baseline); the
            // fast paths have taken `last_vdom` by now, so it is not the test.
            self.html_deferred = self.defer_html && patches.as_deref().is_some_and(|p| p != "[]");
            let hydrated_html = if self.html_deferred {
                String::new()
            } else {
                new_vdom.to_html_in(Some(root_ns))
            };
            let serialize_ms = t_serial_start.elapsed().as_secs_f64() * 1000.0;

            let total_ms = t_start.elapsed().as_secs_f64() * 1000.0;

            // Store timing for Python to read
            self.last_render_timing = Some(RenderTiming {
                render_ms,
                parse_ms,
                diff_ms,
                serialize_ms,
                total_ms,
                html_len: html.len(),
                fast_path,
            });

            // Cache HTML for dj-update="ignore" subtrees so subsequent
            // to_html() calls skip serialization for those sections.
            cache_ignore_subtree_html_in(&mut new_vdom, root_ns);

            // Cache the rendered HTML for text-only fast path on next render
            self.last_html = Some(html);

            self.last_vdom = Some(new_vdom);
            self.last_root_ns = Some(root_ns);
            self.version += 1;
            self.epoch = next_epoch();

            // Fragment→VDOM text node map for the text fast path on later renders.
            // Each plain-text fragment is matched to a VDOM text node by BYTE
            // POSITION in the assembled HTML (#1617 — content equality is
            // insufficient when a variable is adjacent to literal template text).
            //
            // #2999: a full parse can change structure (a text node that went
            // whitespace-only disappears), so the map built against the old
            // tree is stale — drop it. Before this reset, a fragment that
            // emptied and refilled kept being patched at a path that no
            // longer existed.
            //
            // #3013: it is NOT rebuilt here. Building it after every full parse
            // cost ~13% of render_with_diff on a large block list whose renders
            // never take the text fast path; the fast path builds it on demand.
            if took_full_parse {
                self.fragment_text_map = None;
            }

            // Rebuild the text-region fast-path index whenever we just went
            // through the full html5ever parse (structure may have changed)
            // or no index exists yet. Fast-path renders only change text
            // CONTENT — positions and count stay stable — so the old index
            // remains valid and we skip the rebuild.
            if root_ns != Namespace::Html {
                self.text_node_index = None;
            } else if took_full_parse || self.text_node_index.is_none() {
                if let (Some(ref html_str), Some(ref vdom)) = (&self.last_html, &self.last_vdom) {
                    let index = build_text_node_index(html_str, vdom);
                    self.text_node_index = if index.is_empty() { None } else { Some(index) };
                }
            }

            Ok((hydrated_html, patches, self.version))
        });
        if result.is_ok() && !authenticate {
            self.authenticated_partial_root = false;
            self.authenticated_model_fields.clear();
        }
        result
    }

    /// The body of `patch_component_subtree` and `patch_island_subtree`: the
    /// node is the one whose `attr` equals `component_id`.
    fn patch_marked_subtree(
        &mut self,
        attr: &'static str,
        component_id: String,
        html: String,
        bump_version: bool,
    ) -> PyResult<Option<(String, String, u64)>> {
        guard_panic("patch_marked_subtree", move || {
            use std::time::Instant;
            let t_start = Instant::now();
            self.wake();

            let accumulate_ids = self.accumulate_ids.clone();
            let (Some(vdom), Some(root_ns)) = (self.last_vdom.as_mut(), self.last_root_ns) else {
                return Ok(None);
            };
            let mut paths = find_paths_by_attr(vdom, attr, &component_id);
            if paths.len() != 1 {
                return Ok(None);
            }
            let path = paths.pop().expect("one path");
            // The fragment is parsed in an HTML context, so the node must be
            // an HTML element in the page too.
            if djust_vdom::namespace_at_path(vdom, root_ns, &path) != Some(Namespace::Html) {
                return Ok(None);
            }
            // The full path never patches inside a `dj-update="ignore"` region
            // (the old children are spliced back before the diff) and addresses
            // a `[dj-virtual]` list's rows by key, not by path. A component
            // under either would be patched differently here — not exact.
            {
                let mut node: &VNode = vdom;
                let mut ancestors = Vec::with_capacity(path.len() + 1);
                ancestors.push(node);
                for &idx in &path {
                    node = match node.children.get(idx) {
                        Some(n) => n,
                        None => return Ok(None),
                    };
                    ancestors.push(node);
                }
                if ancestors.iter().any(|n| {
                    n.attrs.get("dj-update").map(String::as_str) == Some("ignore")
                        || n.attrs.contains_key("dj-virtual")
                        || is_accumulating_container(n, &accumulate_ids)
                }) {
                    return Ok(None);
                }
            }

            // dj-id continuity: fresh ids for inserted nodes must not collide
            // with survivors anywhere in the page (#1550 / #1552).
            if let Some(max_id) = djust_vdom::max_djust_id_in(vdom) {
                djust_vdom::ensure_id_counter_at_least(max_id + 1);
            }
            let parent_tag = match path.split_last() {
                Some((_, parent)) => get_vdom_node_mut(vdom, parent)
                    .map(|n| n.tag.clone())
                    .unwrap_or_else(|| "body".to_string()),
                None => "body".to_string(),
            };

            let t_parse = Instant::now();
            let mut roots = match parse_html_fragment(&html, &parent_tag) {
                Ok(roots) => roots,
                Err(_) => return Ok(None),
            };
            if roots.len() != 1 {
                return Ok(None);
            }
            let mut new_node = roots.pop().expect("one root");
            if new_node.attrs.get(attr) != Some(&component_id) {
                return Ok(None);
            }
            // The full path accumulates a `dj-update` container's rows (they are
            // spliced from the whole tree); a fragment holding one is left to it.
            if holds_accumulating_container(&new_node, &accumulate_ids) {
                return Ok(None);
            }
            // The fragment was parsed on its own, so it may be as deep as a
            // page; grafted at `path` it must still fit under the page's
            // nesting limit. If not, the full path (which parses the whole
            // page and applies the limit there) handles it.
            if path.len() + new_node.element_depth() > djust_vdom::MAX_VDOM_DEPTH {
                return Ok(None);
            }
            // Exactness check (review of #2920 🟡2): the page parse can
            // relocate part of a component's markup OUTSIDE its wrapper —
            // foster-parenting of a nested `<table>`, `<option>`/`<input>`
            // under a `<select>` — and a fragment parse in the same context
            // does not. Re-parse the markup the page was rendered with and
            // diff it against the node the page holds: any difference means
            // the wrapper does not contain what the full path would give it,
            // so the scoped patch would leave the relocated part stale.
            let old_html = match self.state.get(&component_id) {
                Some(Value::String(s)) | Some(Value::SafeString(s)) => s.clone(),
                _ => return Ok(None),
            };
            let mut old_roots = match parse_html_fragment(&old_html, &parent_tag) {
                Ok(roots) => roots,
                Err(_) => return Ok(None),
            };
            if old_roots.len() != 1 {
                return Ok(None);
            }
            let mut reparsed_old = old_roots.pop().expect("one root");
            let parse_ms = t_parse.elapsed().as_secs_f64() * 1000.0;

            let Some(old_node) = get_vdom_node_mut(vdom, &path) else {
                return Ok(None);
            };
            splice_ignore_subtrees(old_node, &mut reparsed_old);
            if !djust_vdom::diff::diff_nodes(old_node, &reparsed_old, &[]).is_empty() {
                return Ok(None);
            }
            let t_diff = Instant::now();
            splice_ignore_subtrees(old_node, &mut new_node);
            let patches =
                djust_vdom::diff::diff_nodes_in(old_node, &new_node, &path, Some(Namespace::Html));
            sync_ids(old_node, &mut new_node);
            cache_ignore_subtree_html_in(&mut new_node, Namespace::Html);
            *old_node = new_node;
            let diff_ms = t_diff.elapsed().as_secs_f64() * 1000.0;

            let t_serial = Instant::now();
            let full_html = vdom.to_html_in(Some(root_ns));
            let patches_json = serde_json::to_string(&patches)
                .map_err(|e| PyErr::new::<pyo3::exceptions::PyValueError, _>(e.to_string()))?;
            let serialize_ms = t_serial.elapsed().as_secs_f64() * 1000.0;

            if bump_version {
                self.version += 1;
            }
            self.epoch = next_epoch();
            self.last_html = Some(full_html.clone());
            self.node_html_cache = Vec::new();
            self.node_child_cache = Vec::new();
            self.fragment_text_map = None;
            self.text_node_index = None; // positions moved; rebuilt by the next full parse
            self.set_component_html(component_id, html);
            self.last_render_timing = Some(RenderTiming {
                render_ms: 0.0,
                parse_ms,
                diff_ms,
                serialize_ms,
                total_ms: t_start.elapsed().as_secs_f64() * 1000.0,
                html_len: full_html.len(),
                fast_path: FAST_PATH_COMPONENT,
            });
            Ok(Some((full_html, patches_json, self.version)))
        })
    }

    /// ADR-032 D3: after a scoped patch, `state[component_id]` is the
    /// component's new HTML (safe) so a later page render sees what the page
    /// shows. A copy-on-write door like `set_state` — a render holding the
    /// map is never written through.
    pub fn set_component_html(&mut self, component_id: String, html: String) {
        self.loop_render_cache.notify_state_replaced(&component_id);
        std::sync::Arc::make_mut(&mut self.state)
            .insert(component_id.clone(), Value::SafeString(html));
        self.safe_keys.insert(component_id);
    }

    /// Rust core of `update_state_items`: replace the rows at `indices` of
    /// the list `key` with `values`, already converted. `false` (nothing
    /// written) when `key` is not a list or an index is out of range.
    /// Writes through `make_mut`, so a render holding the map keeps its copy.
    fn replace_state_items(&mut self, key: &str, indices: Vec<usize>, values: Vec<Value>) -> bool {
        let len = match self.state.get(key) {
            Some(Value::List(items)) => items.len(),
            _ => return false,
        };
        if indices.len() != values.len() || indices.iter().any(|&index| index >= len) {
            return false;
        }
        self.pending_partial_page = None;
        if !self.safe_keys.is_empty() {
            self.safe_keys.remove(key);
            let prefix = format!("{key}.");
            self.safe_keys.retain(|k| !k.starts_with(&prefix));
        }
        if let Some(Value::List(items)) = std::sync::Arc::make_mut(&mut self.state).get_mut(key) {
            for (&index, value) in indices.iter().zip(values) {
                items[index] = value;
            }
            self.loop_render_cache.notify_state_replace(key, &indices);
        }
        true
    }

    /// Rust core of `apply_list_deltas`: apply validated replace/insert/remove
    /// operations to `self.state[key]` through `Arc::make_mut` so a render
    /// holding the map keeps its copy (#4528).
    fn apply_state_list_deltas(&mut self, key: &str, ops: Vec<ListDeltaOp>) -> bool {
        let mut sim_len = match self.state.get(key) {
            Some(Value::List(items)) => items.len(),
            _ => return false,
        };
        for op in &ops {
            match *op {
                ListDeltaOp::Replace(idx, _) => {
                    if idx >= sim_len {
                        return false;
                    }
                }
                ListDeltaOp::Insert(idx, _) => {
                    if idx > sim_len {
                        return false;
                    }
                    sim_len += 1;
                }
                ListDeltaOp::Remove(idx) => {
                    if idx >= sim_len {
                        return false;
                    }
                    sim_len -= 1;
                }
            }
        }
        self.pending_partial_page = None;
        if !self.safe_keys.is_empty() {
            self.safe_keys.remove(key);
            let prefix = format!("{key}.");
            self.safe_keys.retain(|k| !k.starts_with(&prefix));
        }
        if let Some(Value::List(items)) = std::sync::Arc::make_mut(&mut self.state).get_mut(key) {
            for op in ops {
                match op {
                    ListDeltaOp::Replace(idx, val) => {
                        items[idx] = val;
                        self.loop_render_cache.notify_state_replace(key, &[idx]);
                    }
                    ListDeltaOp::Insert(idx, val) => {
                        items.insert(idx, val);
                        self.loop_render_cache.notify_state_insert(key, idx);
                    }
                    ListDeltaOp::Remove(idx) => {
                        items.remove(idx);
                        self.loop_render_cache.notify_state_remove(key, idx);
                    }
                }
            }
        }
        true
    }

    /// Shared core of `update_state` (the Python entry point) and
    /// `update_state_rust` (the Rust tests' entry point: the
    /// `HashMap<String, Value>` a Rust caller builds has no live Python
    /// container backing it, so it carries no #2510-class reentrancy risk).
    /// `update_state` does the safe, snapshot-based Python-dict-to-HashMap
    /// conversion FIRST (#2510, round 4) and then delegates here.
    fn apply_state_update(&mut self, updates: HashMap<String, Value>) {
        self.pending_partial_page = None;
        // Replacing a value REVOKES the safety granted to the old one (#2300).
        //
        // Relying on the caller to re-send the full safe-key set every render
        // is the weaker guarantee: it holds only while every call site
        // remembers, and the bug this fixes was exactly a call site that did
        // not. Tying the grant to the value instead makes staleness
        // structurally impossible — a grant cannot outlive the value it was
        // granted for, whoever is driving the API.
        //
        // Scoped per key rather than wholesale, because `update_state` is a
        // partial merge: clearing everything would revoke grants for keys this
        // call never touched. Updating `p` drops `p` and its `p.0` / `p.items`
        // descendants; a grant on an untouched `q` survives.
        if !self.safe_keys.is_empty() {
            for key in updates.keys() {
                self.safe_keys.remove(key);
                let prefix = format!("{key}.");
                self.safe_keys.retain(|k| !k.starts_with(&prefix));
            }
        }
        for key in updates.keys() {
            self.loop_render_cache.notify_state_replaced(key);
        }
        std::sync::Arc::make_mut(&mut self.state).extend(updates);
    }

    // ---------------------------------------------------------------------
    // #1970 parse-cache helpers (associated fns — no `self` borrow conflict
    // with the live `loop_cache` local in `render_with_diff`).
    // ---------------------------------------------------------------------

    /// Reconstruct the FULL rendered HTML from the REDUCED html (with `<dj-pc>`
    /// placeholders) plus the per-render manifest (which carries every eligible
    /// item's full `item_html` in document order). Each `<dj-pc h="<hex>">…
    /// </dj-pc>` occurrence is replaced, in document order, by the manifest's
    /// next placeholder entry's `item_html`. Used so every existing consumer
    /// (`last_html`, fast paths, full-parse fallback, `html_len`) sees the full
    /// html exactly as the cache-OFF path would produce it.
    fn reconstruct_full_loop_html(
        reduced_html: &str,
        manifest: &[djust_templates::loop_cache::ManifestEntry],
        sentinel_tag: &str,
    ) -> String {
        // Match ONLY this render's nonce-bearing sentinel tag (#1970 security):
        // a `|safe` item rendering a literal `<dj-pc ...>` (no nonce) is NOT
        // matched, so it is never stripped/dropped here.
        // Placeholder entries in document order.
        let mut ph_iter = manifest.iter().filter(|m| m.placeholder);
        Self::expand_loop_placeholders(reduced_html, &mut ph_iter, sentinel_tag)
    }

    /// Expand every `<{sentinel_tag} …></{sentinel_tag}>` in `reduced_html`,
    /// in document order, with the next entries of `ph_iter`.
    fn expand_loop_placeholders<'m>(
        reduced_html: &str,
        ph_iter: &mut impl Iterator<Item = &'m djust_templates::loop_cache::ManifestEntry>,
        sentinel_tag: &str,
    ) -> String {
        let tag = sentinel_tag;
        let mut out = String::with_capacity(reduced_html.len());
        let mut rest = reduced_html;
        let open = format!("<{tag} ");
        let close = format!("</{tag}>");
        while let Some(start) = rest.find(&open) {
            // Find the end of this placeholder element: `</dj-pc>`.
            match rest[start..].find(&close) {
                Some(end_rel) => {
                    let end = start + end_rel + close.len();
                    out.push_str(&rest[..start]);
                    if let Some(entry) = ph_iter.next() {
                        out.push_str(&entry.item_html);
                    }
                    rest = &rest[end..];
                }
                None => {
                    // Malformed (no close) — emit the remainder verbatim and stop.
                    out.push_str(rest);
                    return out;
                }
            }
        }
        out.push_str(rest);
        out
    }

    /// Attempt the #1970 parse-cache splice. Parse the REDUCED html (cheap),
    /// build the `hash -> cached subtree` map from the parse cache for every
    /// placeholder hash, splice + re-walk dj-ids from `counter_base`, and
    /// validate. Returns `Some(new_vdom)` on success or `None` to signal the
    /// caller to fall back to a full parse (any cache miss for a placeholder
    /// hash, a found-count/placeholder-count mismatch — e.g. foster-parenting
    /// relocated a placeholder — or a residual placeholder). Also populates the
    /// parse cache for parse-MISS items recorded in the manifest so a future
    /// reorder hits.
    fn try_parse_cache_splice(
        reduced_html: &str,
        manifest: &[djust_templates::loop_cache::ManifestEntry],
        loop_cache: &mut djust_templates::loop_cache::LoopRenderCache,
        counter_base: u64,
    ) -> Option<(VNode, Namespace)> {
        // Build the subtree map for placeholder (parse-HIT) items.
        let placeholder_hashes: Vec<u64> = manifest
            .iter()
            .filter(|m| m.placeholder)
            .map(|m| m.hash)
            .collect();
        let expected = placeholder_hashes.len();
        if expected == 0 {
            return None;
        }
        // This render's nonce-bearing sentinel tag (`dj-pc-<nonce>`). 0 nonce
        // (no render) → bail to full parse.
        let nonce = loop_cache.nonce();
        if nonce == 0 {
            return None;
        }
        let sentinel_tag = djust_templates::loop_cache::placeholder_tag(nonce);

        let mut subtrees: std::collections::HashMap<u64, Vec<VNode>> =
            std::collections::HashMap::with_capacity(expected);
        for &h in &placeholder_hashes {
            // get_parsed clones the cached roots (and bumps parse_hits).
            // `?` is the cache-miss fall-back: a miss for any placeholder means
            // the reduced-parse path cannot be completed, so bail to a full parse.
            let roots = loop_cache.get_parsed(h)?;
            subtrees.entry(h).or_insert(roots);
        }

        // Parse the reduced html. Use continue (no reset) — the re-walk fixes
        // all ids from counter_base, so the parse's own ids are irrelevant.
        let (mut tree, root_ns) = parse_html_continue_with_namespace(reduced_html).ok()?;

        // Splice cached subtrees into the nonce-tagged placeholders and re-walk
        // dj-ids.
        let found =
            djust_vdom::splice_loop_placeholders(&mut tree, &subtrees, counter_base, &sentinel_tag)
                .ok()?;
        // Validation: every placeholder must have been found and replaced, and
        // no `dj-pc-*` sentinel may remain (defense-in-depth against foster-
        // parenting relocation dropping/moving a placeholder so the structure
        // silently differs). The prefix check also catches a stray sentinel
        // whose nonce somehow didn't match (it never should).
        if found != expected
            || djust_vdom::tree_contains_tag_prefix(&tree, djust_vdom::LOOP_PLACEHOLDER_TAG_PREFIX)
        {
            return None;
        }
        // Each cached item was parsed on its own, so spliced into the page it
        // can nest past the page-wide limit. A full parse applies the limit
        // to the whole page, so let it handle that page.
        if tree.element_depth() > djust_vdom::MAX_VDOM_DEPTH {
            return None;
        }

        // Populate the parse cache for parse-MISS items (changed/new items that
        // emitted real HTML this render) so a future reorder hits.
        Self::populate_parse_cache_from_manifest(manifest, loop_cache);

        Some((tree, root_ns))
    }

    /// Parse + cache the subtree for every parse-MISS item (placeholder=false)
    /// in the manifest that is not already cached. Each item is parsed once via
    /// a body-context fragment parse (the foster-safe gate guarantees the item
    /// root is a non-table/non-select element, so body context reproduces the
    /// full-parse subtree). Ids are stripped is unnecessary — the assembled
    /// tree is always re-walked — so we cache the raw parsed roots.
    fn populate_parse_cache_from_manifest(
        manifest: &[djust_templates::loop_cache::ManifestEntry],
        loop_cache: &mut djust_templates::loop_cache::LoopRenderCache,
    ) {
        // CRITICAL (#1970): the fragment parses below advance the SHARED
        // thread-local id counter. Their ids are throwaway (the assembled tree
        // is always re-walked), but if we let them advance the counter we
        // POLLUTE the id base of the NEXT render's parse — a `parse_html_continue`
        // continues from wherever the counter sits, so an inflated counter makes
        // the next render's freshly-inserted items get ids HIGHER than the
        // cache-OFF path would assign (observed: appended item id `f` vs `c`).
        // Save + restore the counter around the population parses so they are
        // counter-NEUTRAL.
        let saved_counter = djust_vdom::get_id_counter();
        for m in manifest.iter().filter(|m| !m.placeholder) {
            if loop_cache.has_parsed(m.hash) {
                continue;
            }
            // Body-context fragment parse: returns the item's root VNodes.
            if let Ok(roots) = djust_vdom::parse_html_fragment(&m.item_html, "body") {
                loop_cache.insert_parsed(m.hash, roots);
            }
            // On a fragment parse error we simply skip caching this item — the
            // next render will try again; correctness is unaffected (it just
            // won't get a parse-cache hit).
        }
        djust_vdom::set_id_counter(saved_counter);
    }
}

/// Render Markdown to sanitised HTML.
///
/// Wraps [`djust_templates::markdown::render_markdown`] for Python. Raw HTML
/// is always escaped (`Options::ENABLE_HTML` is never set); `javascript:`,
/// `vbscript:`, and `data:` URL schemes in links/images are neutralised to
/// `#`. Inputs larger than 10 MiB are returned as an escaped `<pre>` without
/// hitting the parser.
///
/// Args:
///     src: Markdown source string.
///     provisional: Split the trailing unfinished line off as escaped text
///         (streaming-safe rendering). Default `True`.
///     tables: Enable GFM tables. Default `True`.
///     strikethrough: Enable `~~strikethrough~~`. Default `True`.
///     task_lists: Enable `- [ ]` / `- [x]` checkboxes. Default `False`.
///
/// Returns:
///     Sanitised HTML as a Python string.
#[pyfunction]
#[pyo3(
    name = "render_markdown",
    signature = (src, *, provisional=true, tables=true, strikethrough=true, task_lists=false)
)]
fn render_markdown_py(
    py: Python<'_>,
    src: String,
    provisional: bool,
    tables: bool,
    strikethrough: bool,
    task_lists: bool,
) -> PyResult<String> {
    guard_panic("render_markdown_py", move || {
        let opts = djust_templates::markdown::RenderOpts {
            provisional,
            tables,
            strikethrough,
            task_lists,
        };
        Ok(py.detach(|| djust_templates::markdown::render_markdown(&src, opts)))
    })
}

/// Drop the ADR-027 handle on this value and on every value nested inside it
/// (#2539). The recursion covers the containers a handle can ride in: a list,
/// a tuple, an object's map, and an `Encoded`'s own `attrs` / `items`.
fn clear_live_handles_in(value: &mut Value) {
    match value {
        Value::Encoded(encoded) => {
            encoded.live = None;
            // A deferred text holds its own handle to the same object (#3769): it goes too, or
            // the form it would ask stays alive through `display` after the clear.
            encoded.display.release_handle();
            for nested in encoded.attrs.values_mut() {
                clear_live_handles_in(nested);
            }
            if let Some(items) = encoded.items.as_mut() {
                for nested in items {
                    clear_live_handles_in(nested);
                }
            }
        }
        Value::List(items) | Value::Tuple(items) | Value::NamedTuple { items, .. } => {
            for nested in items {
                clear_live_handles_in(nested);
            }
        }
        Value::Object(map) => {
            for nested in map.values_mut() {
                clear_live_handles_in(nested);
            }
        }
        Value::DictView { items, .. } => {
            for nested in items {
                clear_live_handles_in(nested);
            }
        }
        _ => {}
    }
}

/// Set the active render timezone for the CALLING THREAD (#2209).
///
/// `name` is an IANA zone (`"America/New_York"`); `None` disables conversion,
/// which is what `USE_TZ = False` wants. Returns `false` if the name was not
/// recognised, leaving the previous value in place — the Python side logs and
/// carries on unconverted rather than 500ing a page over a settings typo.
///
/// Thread-local, not a process global, and deliberately so: djust renders run
/// in `sync_to_async` worker threads, so two connections whose requests
/// activated different zones render concurrently. This mirrors Django, whose
/// own `timezone._active` is a `Local()`.
#[pyfunction]
#[pyo3(signature = (name=None))]
fn set_active_timezone(name: Option<&str>) -> bool {
    djust_templates::timezone::set_active_timezone(name)
}

/// Set the CALLING THREAD's number format (#2221).
///
/// Django localizes a number on its way into the page; the Rust engine used
/// Rust's defaults, so `1234567` rendered without separators in every locale —
/// including the default English one, since `USE_THOUSAND_SEPARATOR` applies
/// regardless of language.
///
/// The parameters come from Python rather than being derived here, which is the
/// inverse of the timezone fix above and deliberate: locale formatting is
/// defined by `django/conf/locale/*/formats.py`, and reimplementing that would
/// be a fork of Django's data rather than a use of it. Pass `None` to disable
/// localization entirely.
/// The trailing `raw_*` triple is Django's `use_l10n=False` format (#2266) —
/// `settings.DECIMAL_SEPARATOR` / `THOUSAND_SEPARATOR` / `NUMBER_GROUPING` read
/// directly, which is what `floatformat`'s `u` suffix formats through. Optional
/// and defaulted to `None` so an embedder (or a build that predates #2266's
/// Python side) keeps the previous four-argument call working and simply gets
/// no unlocalized format, i.e. the digits verbatim — the behaviour `u` had
/// before.
///
/// There is no `raw_use_grouping`: it is `False` by construction on this half,
/// per [`djust_core::locale::set_unlocalized_number_format`].
#[pyfunction]
#[pyo3(signature = (
    decimal_sep=None, thousand_sep=None, grouping=None, use_grouping=false,
    raw_decimal_sep=None, raw_thousand_sep=None, raw_grouping=None,
))]
#[allow(clippy::too_many_arguments)]
fn set_number_format(
    decimal_sep: Option<String>,
    thousand_sep: Option<String>,
    grouping: Option<Vec<usize>>,
    use_grouping: bool,
    raw_decimal_sep: Option<String>,
    raw_thousand_sep: Option<String>,
    raw_grouping: Option<Vec<usize>>,
) {
    match decimal_sep {
        None => djust_core::locale::set_number_format(None),
        Some(dec) => {
            djust_core::locale::set_number_format(Some(djust_core::locale::NumberFormat {
                decimal_sep: dec,
                thousand_sep: thousand_sep.unwrap_or_default(),
                grouping: grouping.unwrap_or_default(),
                use_grouping,
            }))
        }
    }
    match raw_decimal_sep {
        None => djust_core::locale::set_unlocalized_number_format(None),
        Some(dec) => djust_core::locale::set_unlocalized_number_format(Some(
            djust_core::locale::NumberFormat {
                decimal_sep: dec,
                thousand_sep: raw_thousand_sep.unwrap_or_default(),
                grouping: raw_grouping.unwrap_or_default(),
                // Never grouped on its own; `floatformat`'s `g` supplies
                // `force_grouping` at the call site.
                use_grouping: false,
            },
        )),
    }
}

/// The calling thread's number format as `(decimal_sep, thousand_sep, grouping,
/// use_grouping)`, or `None`.
///
/// Exposed so the Python side can ASSERT the wiring took effect rather than
/// assume it — a setter with no getter cannot be tested end to end (#2017).
#[pyfunction]
fn active_number_format() -> Option<(String, String, Vec<usize>, bool)> {
    djust_core::locale::number_format()
        .map(|f| (f.decimal_sep, f.thousand_sep, f.grouping, f.use_grouping))
}

/// The calling thread's `use_l10n=False` number format (#2266), same shape as
/// [`active_number_format`].
///
/// Same reason it exists: the Python side must be able to ASSERT the second
/// format reached Rust, not assume it (#2017).
#[pyfunction]
fn active_unlocalized_number_format() -> Option<(String, String, Vec<usize>, bool)> {
    djust_core::locale::unlocalized_number_format()
        .map(|f| (f.decimal_sep, f.thousand_sep, f.grouping, f.use_grouping))
}

/// The calling thread's active render timezone, or `None`.
///
/// Exposed so the Python side can ASSERT the wiring took effect rather than
/// assume it — a setter with no getter cannot be tested end to end (#2017).
#[pyfunction]
fn active_timezone_name() -> Option<String> {
    djust_templates::timezone::active_timezone_name()
}

/// Convert a Python dict-shaped context to `HashMap<String, Value>` without
/// PyO3's own blanket `HashMap<K, V>: FromPyObject` impl (#2510, round 4).
///
/// That blanket impl (`pyo3-0.29.2/src/conversions/std/map.rs`) does the
/// SAME live-iterator-plus-recursive-extraction as every hand-written loop
/// this bug class was found in — it holds a live `PyDict` iterator over the
/// TOP-LEVEL context dict and calls `Value::extract()` on each value as it
/// goes. Fixing every NESTED arm inside `impl FromPyObject for Value`
/// (the nested-`PyDict` arm; the `__dict__` builder before ADR-027 Step 5
/// deleted it) does not protect this
/// outer layer: if converting one TOP-LEVEL value runs Python that adds a
/// key to the TOP-LEVEL dict itself (not a dict nested inside one of its
/// values), the blanket impl's iterator still panics — confirmed via
/// `render_template("{{ other }}", {"trigger": <a value whose __index__
/// adds "late" to its own parent dict>, "other": "y"})`. Nor could that
/// panic have been caught by `guard_panic`: it happened in PyO3's own FFI
/// argument extraction, before any hand-written function body — including
/// a `guard_panic` closure — ever ran. Snapshotting into an owned `Vec`
/// first, exactly like every other site this bug class was found in, is
/// the only fix. Now that the conversion IS a hand-written call, the two
/// render entry points (`render_template`, `render_template_with_dirs`)
/// make it INSIDE their `guard_panic` closure, so anything that does panic
/// in here surfaces as a `RuntimeError` rather than a `PanicException`
/// (PR #2514 review, finding 4; pinned by
/// `TestTheSnapshotRunsInsideGuardPanic`).
///
/// # The contract the snapshot creates
///
/// The dict is read ONCE, before any value is converted, so a conversion
/// side effect on the dict itself is never observed by this call:
///
/// - a key ADDED to the dict during conversion is not seen — it is absent
///   from the returned map, and `{{ late }}` renders empty;
/// - a key REMOVED from the dict during conversion is still converted from
///   the snapshot, and renders its (now-deleted) value.
///
/// Both halves are pinned by `TestTheSnapshotContractIsPinned` in
/// `python/tests/test_dict_mutation_during_iteration_panic_2510.py`.
fn snapshot_context_to_value_hashmap(
    context: &Bound<'_, PyDict>,
) -> PyResult<HashMap<String, Value>> {
    let pairs: Vec<(Bound<'_, PyAny>, Bound<'_, PyAny>)> = context.iter().collect();
    let mut map = HashMap::with_capacity(pairs.len());
    for (key, value) in pairs {
        let key_str: String = key.extract()?;
        map.insert(key_str, value.extract::<Value>()?);
    }
    Ok(map)
}

/// Build the raw-Python sidecar for a standalone render entry point (#2501).
///
/// The three non-LiveView render paths all take their context as a plain
/// Python dict, so the live objects are right there at the boundary — they
/// were simply dropped once `HashMap<String, Value>` had been extracted from
/// them. Deriving the sidecar from that same dict, HERE, is what makes the fix
/// reach `_rust.render_template(src, ctx)` itself and not only the callers
/// that could be taught to pass an extra argument.
///
/// `djust.serialization.build_render_sidecar` states which values enter and
/// applies the serialization floor to each; see its docstring for both. It is
/// the same module `Context::protect_sidecar` already imports, so this costs
/// one `sys.modules` hit per render, not an import.
///
/// Fail-soft: any error (no Django, `djust.serialization` unimportable — the
/// embedded-crate case) yields an empty sidecar, which is exactly the
/// pre-#2501 behaviour. A render must not fail because a lookup fallback
/// could not be built.
///
/// The failure is LOGGED rather than only swallowed. The two expected causes
/// (no `djust.serialization` on the path) and the unexpected one (a value
/// whose `_protect_sidecar_value` pass raised) degrade to the same silent
/// empty sidecar, whose only symptom is `{{ obj.attr }}` rendering empty —
/// indistinguishable from the bug this function exists to fix. One `debug!`
/// line is the difference between "diagnosable" and "bisect the renderer".
///
/// # What this sidecar holds on each caller's path
///
/// `render_template` / `render_template_with_dirs` called DIRECTLY are handed
/// the caller's own dict, so the objects here are LIVE Python objects and the
/// walk reaches everything Django's `_resolve_lookup` reaches.
///
/// `DjustTemplateBackend` (`python/djust/template/rendering.py`) is different
/// and the difference is deliberate: it runs `serialize_context()` on the
/// context BEFORE calling `render_template_with_dirs`, so what arrives here
/// is the SERIALIZED dict. A Django `Model` is already a dict by then, and
/// `{{ m.greet }}` (a nullary method) resolves through `render_template` and
/// does NOT resolve through the backend. Building the sidecar here rather
/// than pre-serialization is what makes the fix reach `_rust.render_template`
/// itself — a caller that cannot be taught to pass an extra argument — and
/// the backend's narrower reach is the accepted cost. Do not assume live
/// models on that path.
fn entry_sidecar(context: &Bound<'_, PyAny>) -> HashMap<String, Py<PyAny>> {
    match context
        .py()
        .import("djust.serialization")
        .and_then(|m| m.getattr("build_render_sidecar"))
        .and_then(|f| f.call1((context,)))
        .and_then(|d| d.extract::<HashMap<String, Py<PyAny>>>())
    {
        Ok(sidecar) => sidecar,
        Err(err) => {
            tracing::debug!(
                "[djust] raw-Python sidecar unavailable for this render; \
                 object attribute lookups will resolve as empty: {}",
                err
            );
            HashMap::new()
        }
    }
}

#[pyfunction]
#[pyo3(signature = (template_source, context, auto_call=None, string_if_invalid=None, *, autoescape=true, render_env=None))]
fn render_template(
    template_source: String,
    context: &Bound<'_, PyAny>,
    auto_call: Option<bool>,
    string_if_invalid: Option<String>,
    autoescape: bool,
    render_env: Option<PyRef<'_, RenderEnvPy>>,
) -> PyResult<String> {
    guard_panic("render_template", move || {
        // ADR-029: an explicit environment beside `auto_call` /
        // `string_if_invalid` / `autoescape`. `None` (the default) reads the
        // calling thread's cells as this entry always has; `Some` installs
        // the given one for this render only, restored on return — including
        // the conversion below.
        let _render_env = render_env
            .as_ref()
            .map(|e| RenderEnvGuard::install(&e.inner));
        // Inside the closure, not before it (PR #2514 review, finding 4):
        // the conversion runs arbitrary Python through every value's
        // dunders, and a panic in it must surface as a `RuntimeError`, not
        // a `PanicException`, exactly like a panic in the render itself.
        let state: HashMap<String, Value> =
            snapshot_context_to_value_hashmap(context.cast::<PyDict>()?)?;
        let sidecar = entry_sidecar(context);
        // Get template from cache or parse and cache it (#2669).
        let template_arc = cached_template(&template_source)?;

        let _bridge_memo = djust_core::context::BridgeFrameCacheGuard;
        let mut ctx = Context::from_dict(state);
        ctx.set_autoescape(autoescape);
        // ADR-024 kill-switch. `None` keeps `Context::from_dict`'s default of
        // ON, which is Django's behaviour and what a caller reaching this
        // function directly should get; `DjustTemplate.render` passes the
        // project's `DJUST_CONFIG['template_auto_call']`.
        ctx.set_auto_call(auto_call.unwrap_or(true));
        // Django's `Engine.string_if_invalid` (#2517). `None`/absent keeps the
        // default empty string, which renders nothing for a missing variable.
        if let Some(marker) = string_if_invalid.as_deref() {
            ctx.set_string_if_invalid(marker);
        }
        // Plain entry, no VDOM: the `<!--dj-if-->` placeholder (#295) and the
        // boundary pair (#1358) are framework-internal metadata for LiveView
        // diffing, not user-visible HTML. Switch them off at render time
        // rather than stripping them afterwards (#2519): the old post-render
        // regex here was a second mechanism the sibling
        // `render_template_with_dirs` never had, so the backend leaked
        // `<!--dj-if-->` on every false `{% if %}` while this entry was clean.
        ctx.set_emit_dj_if_markers(false);
        ctx.set_raw_py_objects(sidecar);
        // Adds nothing to a dj-model recording of an outer view render.
        let _pause = djust_templates::model_bindings::Pause::begin();
        Ok(template_arc.render(&ctx)?)
    })
}

/// Parse a template without rendering it — the construction-time check
/// behind `DjustTemplate.__init__` (#2549).
///
/// Django's `Engine.from_string` / `get_template` raise `TemplateSyntaxError`
/// before any render; djust parsed lazily at first render, so the same
/// defect surfaced one call later and a defect in an untaken branch never
/// surfaced at all. This goes through `TEMPLATE_CACHE` exactly like the
/// render entry points: a successful parse is cached, so the render that
/// follows does not pay for it twice; a failed parse is never cached (same
/// as today), so a handler registered afterwards is honoured.
/// The attribute a located parse error carries its `(start, end)` byte span
/// on (#2557).
///
/// Set on the `RuntimeError` instance rather than folded into the message, so
/// `str(exc)` is byte-identical to what it has always been and a caller that
/// does not know about the span sees no change at all.
/// `python/djust/template/rendering.py` reads it with `getattr(..., None)` and
/// turns it into Django's `template_debug` dict.
///
/// EVERY `Template::new` call in this crate goes through `span_aware_pyerr`,
/// not just the backend's `compile_template`. The first version attached the
/// span at one of six sites, so `render_template` /
/// `render_template_with_dirs` — the entry `SimpleLiveView` and the plain
/// backend render use — raised a span-less `RuntimeError` and got the
/// pre-#2557 experience. That is the parallel-path-drift shape (#1646); the
/// cure is one wrapper on all six, pinned by
/// `every_template_new_is_span_aware` below.
pub const SPAN_ATTR: &str = "djust_token_span";

#[pyfunction]
#[pyo3(signature = (template_source, template_name=None, *, return_template=false))]
fn compile_template(
    template_source: String,
    template_name: Option<String>,
    return_template: bool,
) -> PyResult<Option<CompiledTemplate>> {
    guard_panic("compile_template", move || {
        // Compilation must validate against the calling engine's current
        // libraries, even when another engine compiled the same source — but
        // "current libraries" is a registry GENERATION, not a request. A hit
        // parsed under this generation has already been validated against
        // exactly this library set; re-parsing it per request re-lexed the
        // whole source on every HTTP GET (review of #2665, finding 2).
        let template = cached_template(&template_source)?;
        // Relative-reference validation is per template NAME, which can differ
        // for the same source, so it runs on hits too (it is a cheap walk).
        if let Some(name) = template_name.as_deref() {
            template
                .validate_relative_references(name)
                .map_err(span_aware_pyerr)?;
        }
        Ok(return_template.then_some(CompiledTemplate { template }))
    })
}

/// The ONE way a parse enters `TEMPLATE_CACHE` (#2669).
///
/// A cache hit is reused only when the entry was validated under the CURRENT
/// tag/filter registry generation; otherwise the source is re-parsed and the template and generation
/// are published together in one cache entry. The generation is read BEFORE the parse so a registry
/// mutation racing the parse leaves the entry stale (a re-parse next time),
/// never falsely current.
///
/// Until #2669 only `compile_template` did this; the five render entry points
/// (`render`, `render_with_diff`, `render_binary_diff`, `render_template`,
/// `render_template_with_dirs`) inserted straight into `TEMPLATE_CACHE` and a
/// template first parsed through one of them was served forever, across an
/// `unregister_custom_filter` — exactly the class the gate exists to prevent,
/// one path over (#1646). Pinned by `template_cache_insert_has_one_site` in
/// `crates/djust_templates/tests/registry_generation_pin.rs`.
/// File content participates in the compiled plan only while its loader
/// identity (path, mtime and length) remains current.
type LazySourceFile = (std::time::SystemTime, u64, Arc<str>);
static LAZY_SOURCE_FILES: Lazy<DashMap<std::path::PathBuf, LazySourceFile>> =
    Lazy::new(DashMap::new);

fn lazy_dependencies(nodes: &[djust_templates::parser::Node], out: &mut Vec<LazyDependency>) {
    use djust_templates::parser::Node;
    for node in nodes {
        match node {
            Node::Include {
                template,
                origin,
                with_vars,
                only,
                ..
            } => out.push(LazyDependency {
                operand: template.clone(),
                origin: origin.clone(),
                bindings: with_vars.clone(),
                only: *only,
            }),
            Node::Extends(target) => out.push(LazyDependency {
                operand: target.clone(),
                origin: None,
                bindings: Vec::new(),
                only: false,
            }),
            _ => {}
        }
        for children in node.child_lists().into_iter().flatten() {
            lazy_dependencies(children, out);
        }
    }
}

fn lazy_source_file(path: &std::path::Path) -> PyResult<Arc<str>> {
    let metadata =
        std::fs::metadata(path).map_err(|e| pyo3::exceptions::PyIOError::new_err(e.to_string()))?;
    let modified = metadata
        .modified()
        .map_err(|e| pyo3::exceptions::PyIOError::new_err(e.to_string()))?;
    if let Some(entry) = LAZY_SOURCE_FILES.get(path) {
        if entry.0 == modified && entry.1 == metadata.len() {
            return Ok(entry.2.clone());
        }
    }
    let source: Arc<str> = Arc::from(
        std::fs::read_to_string(path)
            .map_err(|e| pyo3::exceptions::PyIOError::new_err(e.to_string()))?,
    );
    LAZY_SOURCE_FILES.insert(path.to_owned(), (modified, metadata.len(), source.clone()));
    Ok(source)
}

type ResolvedLazyKey = (u64, String, Vec<(usize, usize)>);
static RESOLVED_LAZY_SYNTAX: Lazy<DashMap<ResolvedLazyKey, bool>> = Lazy::new(DashMap::new);

/// Inspect the compiled, merged tree without executing its values or tags.
/// Placeholders explicitly have no literal authority, just as at render time.
fn resolved_lazy_syntax(nodes: &[djust_templates::parser::Node]) -> bool {
    // Partial calls can reference bodies from a different inheritance layer.
    // Conservatively enable tracking whenever one remains in the merged tree:
    // inspecting the hidden registry recursively would need to follow cycles,
    // and tracking still grants authority only to authored output literals.
    fn has_partial_call(nodes: &[djust_templates::parser::Node]) -> bool {
        use djust_templates::parser::Node;
        nodes.iter().any(|node| {
            matches!(node, Node::PartialCall { .. })
                || node
                    .child_lists()
                    .into_iter()
                    .flatten()
                    .any(|children| has_partial_call(children))
        })
    }
    if has_partial_call(nodes) {
        return true;
    }
    fn literals(
        nodes: &[djust_templates::parser::Node],
        html: &mut String,
        spans: &mut Vec<(usize, usize)>,
    ) {
        use djust_templates::parser::Node;
        for node in nodes {
            if let Node::Text(text) = node {
                let start = html.len();
                html.push_str(text);
                if start < html.len() {
                    spans.push((start, html.len()));
                }
            } else {
                let children = node.child_lists();
                if children.iter().all(Option::is_none) {
                    html.push_str("__opaque__");
                }
                for list in children.into_iter().flatten() {
                    literals(list, html, spans);
                }
            }
        }
    }
    let mut html = String::new();
    let mut spans = Vec::new();
    literals(nodes, &mut html, &mut spans);
    let key = (djust_templates::registry_scope::current(), html, spans);
    if let Some(entry) = RESOLVED_LAZY_SYNTAX.get(&key) {
        return *entry;
    }
    let found = !djust_vdom::lazy_provenance::lazy_elements(&key.1, &key.2).is_empty();
    if RESOLVED_LAZY_SYNTAX.len() >= TEMPLATE_CACHE_MAX {
        RESOLVED_LAZY_SYNTAX.clear();
    }
    RESOLVED_LAZY_SYNTAX.insert(key, found);
    found
}

type LazyFileStamp = Option<(std::time::SystemTime, u64)>;
fn lazy_file_stamp(path: &std::path::Path) -> LazyFileStamp {
    let metadata = std::fs::metadata(path).ok()?;
    Some((metadata.modified().ok()?, metadata.len()))
}
#[derive(Clone)]
struct LazyTreePlan {
    generation: u64,
    found: bool,
    context: Option<(Vec<String>, String)>,
    files: Vec<(std::path::PathBuf, LazyFileStamp)>,
}
type LazyPlanKey = (u64, String, Vec<std::path::PathBuf>, Option<String>, bool);
static LAZY_TREE_PLANS: Lazy<DashMap<LazyPlanKey, LazyTreePlan>> = Lazy::new(DashMap::new);
#[derive(Default)]
struct LazyPlanMemo {
    found: bool,
    keys: Vec<String>,
    context: String,
}
#[derive(Default)]
struct LazyPlanWalk {
    active: std::collections::HashSet<String>,
    memo: HashMap<(String, usize), Vec<LazyPlanMemo>>,
    files: HashMap<std::path::PathBuf, LazyFileStamp>,
    dynamic: bool,
}
/// Shared traversal state and the selector dependencies of this scoped visit.
struct LazyPlanVisit<'a> {
    walk: &'a mut LazyPlanWalk,
    selectors: &'a mut std::collections::HashSet<String>,
}
fn lazy_selector_context(context: &Context, keys: &[String]) -> String {
    let values: Vec<_> = keys
        .iter()
        .map(|key| {
            (
                key,
                djust_templates::renderer::resolve_template_reference(key, context),
            )
        })
        .collect();
    format!("{values:?}")
}
fn watch_lazy_selector(
    expression: &str,
    keys: &mut std::collections::HashSet<String>,
) -> PyResult<()> {
    // Preserve exact dotted/indexed paths. The JIT variable extractor merges
    // roots and normalizes numeric indices for model serialization, which is
    // intentionally too broad (and sometimes too narrow) for selector keys.
    fn watch_operand(operand: &str, keys: &mut std::collections::HashSet<String>) {
        let operand = operand.trim();
        if operand
            .chars()
            .next()
            .is_some_and(|c| c.is_alphabetic() || c == '_')
            && !matches!(operand, "True" | "False" | "None")
            && operand
                .chars()
                .all(|c| c.is_alphanumeric() || matches!(c, '_' | '.'))
        {
            keys.insert(operand.to_owned());
        }
    }
    let parts = djust_templates::filter_lexer::split_pipes(expression);
    watch_operand(parts[0], keys);
    for spec in &parts[1..] {
        let (_, argument) = djust_templates::filter_lexer::split_filter_spec(spec, expression)?;
        if let Some(argument) = argument {
            watch_operand(argument, keys);
        }
    }
    Ok(())
}

fn needs_lazy_tree(
    source: &str,
    dirs: &[std::path::PathBuf],
    context: &Context,
    depth: usize,
    current_name: Option<&str>,
    potential: bool,
) -> PyResult<bool> {
    let generation = djust_templates::registry::registry_generation();
    let key = (
        djust_templates::registry_scope::current(),
        source.to_owned(),
        dirs.to_vec(),
        current_name.map(str::to_owned),
        potential,
    );
    if let Some(plan) = LAZY_TREE_PLANS.get(&key) {
        if plan.generation == generation
            && plan
                .context
                .as_ref()
                .is_none_or(|(keys, saved)| *saved == lazy_selector_context(context, keys))
            && plan
                .files
                .iter()
                .all(|(path, stamp)| lazy_file_stamp(path) == *stamp)
        {
            return Ok(plan.found);
        }
    }
    let mut walk = LazyPlanWalk::default();
    let mut selectors = std::collections::HashSet::new();
    let found = needs_lazy_tree_walk(
        source,
        dirs,
        context,
        depth,
        current_name,
        potential,
        LazyPlanVisit {
            walk: &mut walk,
            selectors: &mut selectors,
        },
    )?;
    // Bound storage independently of the renderer's source cache.
    if LAZY_TREE_PLANS.len() >= 512 {
        LAZY_TREE_PLANS.clear();
    }
    LAZY_TREE_PLANS.insert(
        key,
        LazyTreePlan {
            generation,
            found,
            context: (walk.dynamic || !selectors.is_empty()).then(|| {
                let mut keys: Vec<_> = selectors.into_iter().collect();
                keys.sort();
                let value = lazy_selector_context(context, &keys);
                (keys, value)
            }),
            files: walk.files.into_iter().collect(),
        },
    );
    Ok(found)
}
fn needs_lazy_tree_walk(
    source: &str,
    dirs: &[std::path::PathBuf],
    context: &Context,
    depth: usize,
    current_name: Option<&str>,
    potential: bool,
    visit: LazyPlanVisit<'_>,
) -> PyResult<bool> {
    let LazyPlanVisit { walk, selectors } = visit;
    if depth > 20 {
        return Ok(false);
    }
    let identity = current_name.unwrap_or(source).to_owned();
    if !walk.active.insert(identity.clone()) {
        return Ok(false);
    }
    let key = (identity.clone(), depth);
    if let Some(entries) = walk.memo.get(&key) {
        for entry in entries {
            if entry.context == lazy_selector_context(context, &entry.keys) {
                selectors.extend(entry.keys.iter().cloned());
                walk.active.remove(&identity);
                return Ok(entry.found);
            }
        }
    }
    let mut local_selectors = std::collections::HashSet::new();
    let found = needs_lazy_tree_uncached(
        source,
        dirs,
        context,
        depth,
        current_name,
        potential,
        LazyPlanVisit {
            walk,
            selectors: &mut local_selectors,
        },
    );
    walk.active.remove(&identity);
    if let Ok(value) = found {
        let mut keys: Vec<_> = local_selectors.into_iter().collect();
        keys.sort();
        let saved = lazy_selector_context(context, &keys);
        selectors.extend(keys.iter().cloned());
        walk.memo.entry(key).or_default().push(LazyPlanMemo {
            found: value,
            keys,
            context: saved,
        });
    }
    found
}
fn needs_lazy_tree_uncached(
    source: &str,
    dirs: &[std::path::PathBuf],
    context: &Context,
    depth: usize,
    current_name: Option<&str>,
    potential: bool,
    visit: LazyPlanVisit<'_>,
) -> PyResult<bool> {
    let LazyPlanVisit { walk, selectors } = visit;
    if depth > 20 {
        return Ok(false);
    }
    let template = cached_template(source)?;
    let key = (
        djust_templates::registry_scope::current(),
        source.to_owned(),
    );
    let Some((mut local, mut refs)) = TEMPLATE_CACHE
        .get(&key)
        .map(|entry| (entry.2, entry.3.clone()))
    else {
        return Ok(false);
    };
    for dependency in &refs {
        watch_lazy_selector(&dependency.operand, selectors)?;
    }
    if template.uses_extends() {
        if refs
            .iter()
            .any(|dependency| !dependency.operand.starts_with(['\'', '"']))
        {
            walk.dynamic = true;
        }
        // A source-only pass must defer an unresolved dynamic parent.
        if potential
            && refs.iter().any(|dependency| {
                let token = &dependency.operand;
                !(token.starts_with(['\'', '"'])
                    && token.ends_with(['\'', '"'])
                    && !djust_templates::filter_lexer::has_unquoted_pipe(token))
            })
        {
            return Ok(true);
        }
        let loader = FilesystemTemplateLoader::new(dirs.to_vec());
        let chain = djust_templates::inheritance::build_inheritance_chain_from(
            template.authored_nodes().to_vec(),
            &loader,
            20,
            current_name,
            Some(context),
        )?;
        fn watch_origins(nodes: &[djust_templates::parser::Node], walk: &mut LazyPlanWalk) {
            for node in nodes {
                if let djust_templates::parser::Node::Located {
                    origin: Some(origin),
                    ..
                } = node
                {
                    let path = std::path::PathBuf::from(origin);
                    walk.files.insert(path.clone(), lazy_file_stamp(&path));
                }
                for children in node.child_lists().into_iter().flatten() {
                    watch_origins(children, walk);
                }
            }
        }
        for layer in &chain.layers {
            watch_origins(&layer.nodes, walk);
            let mut parents = Vec::new();
            lazy_dependencies(&layer.nodes, &mut parents);
            for parent in parents {
                watch_lazy_selector(&parent.operand, selectors)?;
                if let Ok(
                    Value::String(name) | Value::SafeString(name) | Value::ModelName(name, _),
                ) =
                    djust_templates::renderer::resolve_template_reference(&parent.operand, context)
                {
                    for dir in dirs {
                        let path = dir.join(&name);
                        walk.files.insert(path.clone(), lazy_file_stamp(&path));
                    }
                }
            }
        }
        let nodes = chain.apply_block_overrides(chain.get_root_nodes());
        local = resolved_lazy_syntax(&nodes);
        refs.clear();
        lazy_dependencies(&nodes, &mut refs);
    }
    if local {
        return Ok(true);
    }
    for dependency in refs {
        watch_lazy_selector(&dependency.operand, selectors)?;
        let token = &dependency.operand;
        let literal = token.starts_with(['\'', '"'])
            && token.ends_with(['\'', '"'])
            && !djust_templates::filter_lexer::has_unquoted_pipe(token);
        if !literal {
            walk.dynamic = true;
        }
        // Pre-render source planning cannot know a dynamic selector yet. It
        // preserves source bytes, but only resolved render planning tracks.
        if potential && !literal {
            return Ok(true);
        }
        // Planning walks EVERY include in the source, outside the `{% if %}`
        // and `{% for %}` that decide whether -- and with which loop variables
        // -- it renders. Django resolves an include's operand and its `with`
        // bindings only when the include itself renders, so an expression
        // that cannot resolve HERE (a loop variable, a name an unrendered
        // branch guards) is not an error in the page. Planning must not
        // invent one: an operand or binding the planner cannot resolve makes
        // the plan unknowable, and an unknowable plan tracks provenance --
        // the conservative answer, whose render is a superset of the
        // untracked one. A real failure still surfaces from the render.
        let Ok(value) = djust_templates::renderer::resolve_template_reference(token, context)
        else {
            return Ok(true);
        };
        let candidates = match value {
            Value::String(name) | Value::SafeString(name) | Value::ModelName(name, _) => vec![name],
            Value::List(values) => values.iter().map(|v| v.to_string()).collect(),
            _ => Vec::new(),
        };
        let mut child_context = if dependency.only {
            Context::new()
        } else {
            context.clone()
        };
        for (name, expression) in dependency.bindings.iter().filter(|_| !potential) {
            let Ok(bound) =
                djust_templates::renderer::resolve_template_reference(expression, context)
            else {
                return Ok(true);
            };
            child_context.bind(name.clone(), bound, false);
        }
        for name in candidates {
            if name.is_empty() {
                continue;
            }
            let Ok(name) = djust_templates::inheritance::construct_relative_path_allow_recursion(
                dependency.origin.as_deref().or(current_name),
                &name,
                true,
            ) else {
                return Ok(true);
            };
            let mut selected = false;
            for dir in dirs {
                let path = dir.join(&name);
                walk.files.insert(path.clone(), lazy_file_stamp(&path));
                if path.is_file() {
                    // A child that cannot be read or parsed is only an error
                    // if the include renders -- the same rule as above.
                    let Ok(child) = lazy_source_file(&path) else {
                        return Ok(true);
                    };
                    let mut child_selectors = std::collections::HashSet::new();
                    let Ok(found) = needs_lazy_tree_walk(
                        &child,
                        dirs,
                        &child_context,
                        depth + 1,
                        Some(&name),
                        potential,
                        LazyPlanVisit {
                            walk,
                            selectors: &mut child_selectors,
                        },
                    ) else {
                        return Ok(true);
                    };
                    // Only bindings consumed by an include selector affect the
                    // plan. Rebase those dependencies into the caller's scope;
                    // unrelated rows/user state never enters a memo/cache key.
                    for key in child_selectors {
                        let (root, suffix) = key
                            .split_once('.')
                            .map_or((key.as_str(), ""), |(a, b)| (a, b));
                        if let Some((_, expression)) = dependency
                            .bindings
                            .iter()
                            .filter(|_| !potential)
                            .find(|(name, _)| name == root)
                        {
                            if !suffix.is_empty()
                                && expression.split('.').all(|part| {
                                    !part.is_empty()
                                        && part.chars().all(|c| c.is_alphanumeric() || c == '_')
                                })
                            {
                                selectors.insert(format!("{expression}.{suffix}"));
                            } else {
                                watch_lazy_selector(expression, selectors)?;
                            }
                        } else if !dependency.only {
                            selectors.insert(key);
                        }
                    }
                    if found {
                        return Ok(true);
                    }
                    selected = true;
                    break;
                }
            }
            if selected {
                break;
            } // Include selection stops at the first existing target.
        }
    }
    Ok(false)
}

/// Check the direct library wrapper before issuing an out-of-band location.
#[pyfunction]
fn child_wrapper_opening_end(html: &str, slot: &str) -> PyResult<usize> {
    djust_vdom::lazy_provenance::child_wrapper_opening_end(html, slot)
        .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("invalid child wrapper"))
}

/// Enter or restore the synchronous render's private deferred-child scope.
#[pyfunction]
fn set_deferred_child_scope(enabled: bool) -> bool {
    deferred_children::set_scope(enabled)
}

/// Locate server-registered child candidates in the browser's HTML5 tree.
#[pyfunction]
fn child_render_regions(
    html: &str,
    candidates: Vec<String>,
    whole_page: bool,
    owner_wrapper: bool,
) -> PyResult<HashMap<String, String>> {
    let slots = candidates.into_iter().collect();
    djust_vdom::parser::child_render_regions(html, &slots, whole_page, owner_wrapper)
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Authenticate a full rendered page before replacing its exact HTML5 node.
/// Spans must have passed the template renderer's blank/opaque liveness checks.
#[pyfunction]
#[pyo3(signature = (html, spans, exact_range=true))]
fn authenticated_root_shell(
    html: &str,
    spans: Vec<(usize, usize)>,
    exact_range: bool,
) -> PyResult<(usize, usize)> {
    let root = djust_vdom::lazy_provenance::authenticated_live_root(html, &spans)
        .map_err(authenticated_root_error)?;
    if exact_range {
        authenticated_source_range(html, &root)
    } else {
        Ok(root.opening)
    }
}

fn authenticated_source_range(
    html: &str,
    root: &djust_vdom::lazy_provenance::AuthenticatedRoot,
) -> PyResult<(usize, usize)> {
    use djust_vdom::lazy_provenance::AuthenticatedRootError;
    let span = find_root_span(html.as_bytes(), true)
        .ok_or_else(|| authenticated_root_error(AuthenticatedRootError::UnsafeSourceRange))?;
    if span.open_start != root.opening.0 {
        return Err(authenticated_root_error(
            AuthenticatedRootError::UnsafeSourceRange,
        ));
    }
    let (close_start, end) = span
        .close
        .ok_or_else(|| authenticated_root_error(AuthenticatedRootError::UnsafeSourceRange))?;
    djust_vdom::lazy_provenance::validate_root_fragment(html, root, close_start)
        .map_err(authenticated_root_error)?;
    djust_vdom::lazy_provenance::validated_root_range(html, root, end)
        .map_err(authenticated_root_error)
}

fn root_namespace_change_error() -> PyErr {
    pyo3::exceptions::PyRuntimeError::new_err(
        "LiveView root namespace changed; perform a full navigation",
    )
}

fn authenticated_root_error(error: djust_vdom::lazy_provenance::AuthenticatedRootError) -> PyErr {
    let message = format!("Unable to identify the authored LiveView root: {error}");
    Python::attach(|py| {
        py.import("django.core.exceptions")
            .and_then(|module| module.getattr("ImproperlyConfigured"))
            .and_then(|class| class.call1((message.as_str(),)))
            .map(PyErr::from_value)
            .unwrap_or_else(|_| pyo3::exceptions::PyRuntimeError::new_err(message))
    })
}

/// Select authored-root mode for any dependency: an included or inherited
/// template can independently gain a root-bearing partial after this view is
/// cached. Dynamic selectors are classified from the actual render, never by
/// resolving them here.
#[pyfunction]
#[pyo3(signature = (source, dirs, template_name=None))]
fn template_needs_authenticated_partial_root(
    source: &str,
    dirs: Vec<PathBuf>,
    template_name: Option<&str>,
) -> PyResult<bool> {
    let _ = (dirs, template_name);
    let template = cached_template(source)?;
    if partial_def_may_contain_root(template.authored_nodes()) {
        return Ok(true);
    }
    let mut refs = Vec::new();
    lazy_dependencies(template.authored_nodes(), &mut refs);
    Ok(!refs.is_empty())
}

#[pyfunction]
fn template_needs_provenance(source: &str, dirs: Vec<std::path::PathBuf>) -> PyResult<bool> {
    needs_lazy_tree(source, &dirs, &Context::new(), 0, None, true)
}

fn cached_template(template_source: &str) -> PyResult<Arc<Template>> {
    let generation = djust_templates::registry::registry_generation();
    let key = (
        djust_templates::registry_scope::current(),
        template_source.to_owned(),
    );
    if let Some(entry) = TEMPLATE_CACHE.get(&key) {
        if entry.1 == generation {
            return Ok(entry.0.clone());
        }
    }
    let template = Arc::new(Template::new(template_source).map_err(span_aware_pyerr)?);
    let (tokens, offsets) = djust_templates::lexer::tokenize_spanned(template_source)?;
    let spans: Vec<_> = tokens
        .iter()
        .zip(offsets)
        .filter_map(|(token, span)| {
            matches!(token, djust_templates::lexer::Token::Text(_)).then_some(span)
        })
        .collect();
    let local = !djust_vdom::lazy_provenance::lazy_elements(template_source, &spans).is_empty();
    let mut refs = Vec::new();
    lazy_dependencies(template.authored_nodes(), &mut refs);
    // Sources built per call (e-mail templates, templates stored in rows) would
    // otherwise keep every parse for the life of the process.
    if TEMPLATE_CACHE.len() >= TEMPLATE_CACHE_MAX {
        TEMPLATE_CACHE.clear();
    }
    TEMPLATE_CACHE.insert(key, (template.clone(), generation, local, refs));
    Ok(template)
}

/// Convert a template error to a `PyErr`, preserving its source span (#2557).
///
/// `From<DjangoRustError> for PyErr` stringifies, which throws the position
/// away; this keeps the same message and hangs the span off the exception
/// instance so Python can build `template_debug` from it. A failure to set the
/// attribute is swallowed on purpose: the ORIGINAL error is what the caller
/// must see, and a missing span degrades to exactly the pre-#2557 behaviour.
fn span_aware_pyerr(err: djust_core::DjangoRustError) -> PyErr {
    let span = err.span();
    let py_err: PyErr = err.into();
    if let Some((start, end)) = span {
        Python::attach(|py| {
            let _ = py_err.value(py).setattr(SPAN_ATTR, (start, end));
        });
    }
    py_err
}

/// Whether `TEMPLATE_CACHE` already holds a parse of this exact source.
///
/// A test-support probe for the #2549 "one parse, not two" claim: after
/// `compile_template(src)` the render entry points find the cached
/// `Template` instead of parsing again. Read-only.
#[pyfunction]
fn template_cache_contains(template_source: &str) -> bool {
    TEMPLATE_CACHE.contains_key(&(
        djust_templates::registry_scope::current(),
        template_source.to_owned(),
    ))
}

/// Internal bridge probe: a global fallback cannot validate an engine binding.
#[pyfunction]
fn registry_entry_is_local(name: &str, kind: &str) -> bool {
    if kind == "filter" {
        djust_templates::filter_registry::has_local_filter(name)
    } else {
        djust_templates::registry::has_local_handler(name, kind)
    }
}

/// Release storage when a Django backend and its compiled wrappers are gone.
#[pyfunction]
fn release_registry_namespace(namespace: u64) -> PyResult<()> {
    if namespace == 0 {
        return Ok(());
    }
    djust_templates::registry::release_namespace(namespace)?;
    djust_templates::filter_registry::release_namespace(namespace)?;
    djust_templates::inheritance::release_registry_namespace(namespace);
    TEMPLATE_CACHE.retain(|(scope, _), _| *scope != namespace);
    RESOLVED_LAZY_SYNTAX.retain(|(scope, _, _), _| *scope != namespace);
    LAZY_TREE_PLANS.retain(|(scope, _, _, _, _), _| *scope != namespace);
    Ok(())
}

/// Current tag/filter registry generation (test-support probe, #2668).
#[pyfunction]
fn registry_generation() -> u64 {
    djust_templates::registry::registry_generation()
}

/// Generation a cached parse of this exact source was validated under, or
/// `None` if `compile_template` has not stored it (test-support probe, #2668).
/// `== registry_generation()` means the next `compile_template` is a hit.
#[pyfunction]
fn template_compiled_at_generation(template_source: &str) -> Option<u64> {
    TEMPLATE_CACHE
        .get(&(
            djust_templates::registry_scope::current(),
            template_source.to_owned(),
        ))
        .map(|entry| entry.1)
}

/// Fast template rendering with template directories for {% include %} support
///
/// This function extends render_template to support {% include %} tags by
/// providing template directories for the Rust renderer to load included templates.
///
/// # Arguments
/// * `template_source` - The template source string to render
/// * `context` - Template context variables
/// * `template_dirs` - List of directories to search for included templates
///
/// # Returns
/// The rendered HTML string
// Preserve the existing Python positional API while adding an optional
// original-object sidecar for backend callers.
#[allow(clippy::too_many_arguments)]
#[pyfunction]
#[pyo3(signature = (template_source, context, template_dirs, safe_keys=None, auto_call=None, string_if_invalid=None, template_name=None, raw_context=None, *, autoescape=true, compiled_template=None, assignments=None, uncached_template_dirs=None, dj_model_bindings=None))]
fn render_template_with_dirs(
    template_source: String,
    context: &Bound<'_, PyAny>,
    template_dirs: Vec<String>,
    safe_keys: Option<Vec<String>>,
    auto_call: Option<bool>,
    string_if_invalid: Option<String>,
    template_name: Option<String>,
    raw_context: Option<&Bound<'_, PyDict>>,
    autoescape: bool,
    compiled_template: Option<PyRef<'_, CompiledTemplate>>,
    assignments: Option<&Bound<'_, PyDict>>,
    uncached_template_dirs: Option<Vec<String>>,
    dj_model_bindings: Option<&Bound<'_, PyAny>>,
) -> PyResult<String> {
    guard_panic("render_template_with_dirs", move || {
        use djust_templates::inheritance::FilesystemTemplateLoader;

        // See `render_template` for why this is inside the closure.
        let state: HashMap<String, Value> =
            snapshot_context_to_value_hashmap(context.cast::<PyDict>()?)?;
        // The backend may JIT-serialize models before this call. Preserve
        // their original identities only through the protected sidecar.
        let sidecar = entry_sidecar(raw_context.map(|raw| raw.as_any()).unwrap_or(context));

        // Get template from cache or parse and cache it
        let template_arc = if let Some(compiled) = compiled_template {
            compiled.template.clone()
        } else {
            // #2669: generation-gated like every other entry point.
            cached_template(&template_source)?
        };

        let _bridge_memo = djust_core::context::BridgeFrameCacheGuard;
        let mut ctx = Context::from_dict(state);
        ctx.set_autoescape(autoescape);
        // See `render_template` for why `None` means ON.
        ctx.set_auto_call(auto_call.unwrap_or(true));
        // Django's `Engine.string_if_invalid` (#2517). `None`/absent keeps the
        // default empty string, which renders nothing for a missing variable.
        if let Some(marker) = string_if_invalid.as_deref() {
            ctx.set_string_if_invalid(marker);
        }
        // Plain entry (the `DjustTemplateBackend` and `SimpleLiveView` path):
        // no `<!--dj-if-->` markers — see `render_template` (#2519).
        ctx.set_emit_dj_if_markers(false);
        ctx.set_raw_py_objects(sidecar);

        // Mark keys as safe (skip auto-escaping), like Django's SafeData
        if let Some(keys) = safe_keys {
            for key in keys {
                ctx.mark_safe(key);
            }
        }

        // Create filesystem template loader with the provided directories
        let dirs: Vec<PathBuf> = template_dirs.iter().map(PathBuf::from).collect();
        let loader = FilesystemTemplateLoader::new(dirs).with_uncached_dirs(
            uncached_template_dirs
                .unwrap_or_default()
                .into_iter()
                .map(PathBuf::from)
                .collect(),
        );

        // Render with the loader to support {% include %} tags
        // The template's own name is what a relative `{% extends "./x" %}`
        // resolves against (#2517); `None` leaves such a name unchanged.
        // `dj_model_bindings` (a Python set) asks for the template-text
        // dj-model bindings this render emits, recorded during the render
        // itself (`djust_templates::model_bindings`); an embedded child's
        // allowlist is narrowed to them. Without it, any outer recording (a
        // view render whose tag rendered this template) is paused, so this
        // render adds nothing to it.
        let (rendered, fields) = if dj_model_bindings.is_some() {
            let recording = djust_templates::model_bindings::Recording::begin(Vec::new());
            let rendered = template_arc.render_with_loader_named_mut(
                &mut ctx,
                &loader,
                template_name.as_deref(),
            );
            let fields = if rendered.is_ok() {
                recording.finish().0
            } else {
                Vec::new()
            };
            (rendered, fields)
        } else {
            let _pause = djust_templates::model_bindings::Pause::begin();
            let rendered = template_arc.render_with_loader_named_mut(
                &mut ctx,
                &loader,
                template_name.as_deref(),
            );
            (rendered, Vec::new())
        };
        if let Some(target) = dj_model_bindings {
            for field in fields {
                target.call_method1("add", (field,))?;
            }
        }
        if let Some(assignments) = assignments {
            for (name, value) in ctx.root_assignments() {
                assignments.set_item(name, value.into_pyobject(assignments.py())?)?;
            }
        }
        Ok(rendered?)
    })
}

/// Validate render-result spans in the final page's HTML5 tree (#3252).
#[pyfunction]
fn authored_lazy_elements(
    html: &str,
    spans: Vec<(usize, usize)>,
) -> Vec<(usize, usize, String, String)> {
    djust_vdom::lazy_provenance::lazy_elements(html, &spans)
        .into_iter()
        .map(|r| (r.start, r.end, r.view_path, r.trigger))
        .collect()
}

/// The egress normalizer's white-space fold:
/// `djust_core::html_whitespace::fold_whitespace`.
#[pyfunction]
fn fold_html_whitespace(html: &str) -> String {
    djust_core::html_whitespace::fold_whitespace(html)
}

/// Byte ranges [`fold_html_whitespace`] replaces with one space.
#[pyfunction]
fn fold_html_whitespace_edits(html: &str) -> Vec<(usize, usize)> {
    djust_core::html_whitespace::fold_whitespace_edits(html)
}

#[pyfunction]
fn inter_tag_whitespace_edits(html: &str, block_tags: Vec<String>) -> Vec<(usize, usize)> {
    djust_core::html_whitespace::inter_tag_whitespace_edits(html, &block_tags)
}

/// The egress normalizer's inter-tag whitespace pass (#2999).
///
/// Drops the space between two tags unless both neighbours are inline — the
/// same rule the VDOM parser applies — so the normalized WS frame and
/// initial-GET HTML hold exactly the whitespace nodes the server VDOM has.
/// Called by `TemplateMixin._strip_comments_and_whitespace`; see
/// `djust_core::html_whitespace::collapse_inter_tag_whitespace`.
#[pyfunction]
fn collapse_inter_tag_whitespace(html: &str, block_tags: Vec<String>) -> String {
    djust_core::html_whitespace::collapse_inter_tag_whitespace(html, &block_tags)
}

/// The whole egress normalizer (`TemplateMixin._strip_comments_and_whitespace`)
/// for a plain render, run DETACHED from the interpreter so other Python
/// threads run meanwhile: `djust_core::html_whitespace::strip_comments_and_whitespace`.
/// `None` means "an input this port does not model; use the Python normalizer".
#[pyfunction]
fn strip_html_comments_and_whitespace(py: Python<'_>, html: &str) -> PyResult<Option<String>> {
    guard_panic("strip_html_comments_and_whitespace", move || {
        Ok(py.detach(|| djust_core::html_whitespace::strip_comments_and_whitespace(html)))
    })
}

/// Compute diff between two HTML strings.
///
/// `id_keys=True` opts in to keying every element that has no `dj-key` /
/// `data-key` by its `id` (`djust_vdom::key_by_id`, #4228) — for HTML rendered
/// without `dj-if` boundary markers. The default leaves the output unchanged.
#[pyfunction]
#[pyo3(signature = (old_html, new_html, *, id_keys = false))]
fn diff_html(old_html: String, new_html: String, id_keys: bool) -> PyResult<String> {
    guard_panic("diff_html", move || {
        let (mut old, _) = parse_html_with_namespace(&old_html)
            .map_err(|e| PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(e.to_string()))?;
        let (mut new, new_ns) = parse_html_with_namespace(&new_html)
            .map_err(|e| PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(e.to_string()))?;
        if id_keys {
            djust_vdom::key_by_id(&mut old);
            djust_vdom::key_by_id(&mut new);
        }

        let patches = diff_in(&old, &new, new_ns);
        serde_json::to_string(&patches)
            .map_err(|e| PyErr::new::<pyo3::exceptions::PyValueError, _>(e.to_string()))
    })
}

/// Fast JSON serialization for Python objects
/// Converts Python list/dict to JSON string using Rust's serde_json
///
/// Benefits:
/// - Releases Python GIL during serialization (better for concurrent workloads)
/// - More memory efficient for large datasets
/// - Similar performance to Python json.dumps for small datasets
#[pyfunction]
fn fast_json_dumps(py: Python, obj: &Bound<'_, PyAny>) -> PyResult<String> {
    guard_panic("fast_json_dumps", move || {
        // Convert Python object to serde_json::Value
        let value = python_to_json_value(py, obj)?;

        // Release GIL and serialize to JSON string
        py.detach(|| {
            serde_json::to_string(&value).map_err(|e| {
                PyErr::new::<pyo3::exceptions::PyValueError, _>(format!(
                    "JSON serialization error: {e}"
                ))
            })
        })
    })
}

/// Helper function to convert Python objects to serde_json::Value
fn python_to_json_value(py: Python, obj: &Bound<'_, PyAny>) -> PyResult<serde_json::Value> {
    use serde_json::Value as JsonValue;

    if obj.is_none() {
        Ok(JsonValue::Null)
    } else if let Ok(b) = obj.extract::<bool>() {
        Ok(JsonValue::Bool(b))
    } else if let Ok(i) = obj.extract::<i64>() {
        Ok(JsonValue::Number(i.into()))
    } else if djust_core::is_decimal(obj) {
        // Before f64, and a JSON *string* — `DjangoJSONEncoder` parity, and the
        // only JSON shape that carries the digits (#2214).
        Ok(JsonValue::String(obj.str()?.extract::<String>()?))
    } else if let Ok(f) = obj.extract::<f64>() {
        Ok(serde_json::Number::from_f64(f)
            .map(JsonValue::Number)
            .unwrap_or(JsonValue::Null))
    } else if let Ok(s) = obj.extract::<String>() {
        Ok(JsonValue::String(s))
    } else if let Ok(list) = obj.cast::<PyList>() {
        // Snapshotted into an owned `Vec` before recursing, for the same
        // SHAPE as the dict arm below (#2510 sibling) — but not for the
        // same reason, and an earlier version of this comment claimed a
        // panic here that cannot happen (PR #2514 review, finding 2).
        // PyO3's `BoundListIterator` (`pyo3-0.29.2/src/types/list.rs`,
        // `next_unsynchronized`) re-clamps to `length.min(list.len())` on
        // every step, so a list that grows or shrinks under a live
        // iterator simply ends early or late; only `BoundDictIterator`
        // checks the size and panics. Kept as a snapshot anyway: it is the
        // one shape every converter in this bug class now uses, it makes
        // the set of elements converted independent of what a conversion
        // side effect does to the list, and it does not lean on a clamp
        // PyO3 documents nowhere and could change.
        let items: Vec<Bound<'_, PyAny>> = list.iter().collect();
        let mut vec = Vec::with_capacity(items.len());
        for item in items {
            vec.push(python_to_json_value(py, &item)?);
        }
        Ok(JsonValue::Array(vec))
    } else if let Some(pairs) = djust_core::multi_value_dict_pairs(obj) {
        // A Django `QueryDict` / `MultiValueDict`: last value per key, the
        // same rule as the two `Value` converters (#2556, #1646).
        let mut map = serde_json::Map::with_capacity(pairs.len());
        for (key, value) in pairs {
            let key_str = key.extract::<String>()?;
            map.insert(key_str, python_to_json_value(py, &value)?);
        }
        Ok(JsonValue::Object(map))
    } else if let Ok(dict) = obj.cast::<PyDict>() {
        // Same snapshot-before-recurse fix, dict side (#2510 sibling).
        let pairs: Vec<(Bound<'_, PyAny>, Bound<'_, PyAny>)> = dict.iter().collect();
        let mut map = serde_json::Map::with_capacity(pairs.len());
        for (key, value) in pairs {
            let key_str = key.extract::<String>()?;
            map.insert(key_str, python_to_json_value(py, &value)?);
        }
        Ok(JsonValue::Object(map))
    } else {
        // Try to convert to string as fallback
        let s = obj.str()?.extract::<String>()?;
        Ok(JsonValue::String(s))
    }
}

/// Resolve template inheritance
///
/// Given a template path and list of template directories, resolves
/// {% extends %} and {% block %} tags to produce a final merged template string.
///
/// # Arguments
/// * `template_path` - Path to the child template (e.g., "products.html")
/// * `template_dirs` - List of directories to search for templates
///
/// # Returns
/// The merged template string with all inheritance resolved
///
/// With `source`, the child's source is that text (a `from_string` template),
/// and `template_path` names it: in an error, and as the name a relative `./` / `../` reference
/// resolves against (#3920, #4265). A name like `<string>` is not one: a relative name is then
/// left as written and looked up under the template roots.
#[pyfunction]
#[pyo3(signature = (template_path, template_dirs, source=None))]
fn resolve_template_inheritance(
    template_path: String,
    template_dirs: Vec<String>,
    source: Option<String>,
) -> PyResult<String> {
    guard_panic("resolve_template_inheritance", move || {
        use djust_templates::inheritance::resolve_template_inheritance as resolve;
        use djust_templates::inheritance::resolve_template_inheritance_from_source as resolve_source;

        // Convert string paths to PathBuf
        let dirs: Vec<PathBuf> = template_dirs.iter().map(PathBuf::from).collect();

        // Resolve inheritance using AST-based implementation
        let resolved = match source {
            // A placeholder (`<string>`) is not a name to resolve against.
            Some(source) => resolve_source(
                &source,
                &dirs,
                Some(template_path.as_str()).filter(|name| !name.starts_with('<')),
            ),
            None => resolve(&template_path, &dirs),
        }
        .map_err(|e| PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(e.to_string()))?;

        Ok(resolved)
    })
}

// ============================================================================
// Render environment Python binding
// ============================================================================

/// The render environment as a Python-visible value (ADR-029, #2741).
///
/// `RenderEnv.capture()` snapshots the calling thread's cells (what
/// `djust.render_env.apply_render_env` just pushed); the getters exist so a
/// test can assert what was captured rather than assume it (#2017). Passed to
/// `RustLiveView.set_render_env` and `render_template(render_env=...)`.
#[pyclass(frozen, name = "RenderEnv")]
#[derive(Clone)]
pub struct RenderEnvPy {
    inner: RenderEnv,
}

/// `(decimal_sep, thousand_sep, grouping, use_grouping)` — the
/// `active_number_format` shape, so tests compare like with like.
type NumberFormatTuple = (String, String, Vec<usize>, bool);

fn number_format_tuple(f: &djust_core::locale::NumberFormat) -> NumberFormatTuple {
    (
        f.decimal_sep.clone(),
        f.thousand_sep.clone(),
        f.grouping.clone(),
        f.use_grouping,
    )
}

#[pymethods]
impl RenderEnvPy {
    /// Snapshot the calling thread's render cells.
    #[staticmethod]
    fn capture() -> Self {
        RenderEnvPy {
            inner: djust_templates::render_env::capture(),
        }
    }

    /// The captured IANA zone name, or `None`.
    #[getter]
    fn timezone(&self) -> Option<String> {
        self.inner.timezone.clone()
    }

    /// The captured localized number format, or `None`.
    #[getter]
    fn number_format(&self) -> Option<NumberFormatTuple> {
        self.inner.number_format.as_ref().map(number_format_tuple)
    }

    /// The captured `use_l10n=False` format (#2266), or `None`.
    #[getter]
    fn unlocalized_number_format(&self) -> Option<NumberFormatTuple> {
        self.inner
            .unlocalized_number_format
            .as_ref()
            .map(number_format_tuple)
    }

    fn __repr__(&self) -> String {
        format!("{:?}", self.inner)
    }
}

/// Extract template variables for JIT auto-serialization.
///
/// Parses a Django template and returns a dictionary mapping variable names
/// to lists of their access paths. This enables automatic serialization of
/// only the required Django ORM fields for efficient Rust template rendering.
///
/// # Arguments
///
/// * `template` - Template source string
///
/// # Returns
///
/// Dictionary mapping variable names to lists of attribute paths:
/// - Root variables map to empty lists
/// - Nested variables map to their access paths
/// - Paths are deduplicated and sorted alphabetically
///
/// # Raises
///
/// * `ValueError` - If template cannot be parsed (malformed syntax)
///
/// # Behavior
///
/// - **Empty templates**: Returns empty dict `{}`
/// - **Malformed templates**: Raises `ValueError` with parsing error details
/// - **Duplicate paths**: Automatically deduplicated
/// - **Template tags**: Extracts from for/if/with/block tags
/// - **Filters**: Ignores filters but preserves variable paths
///
/// # Example
///
/// ```python
/// from djust._rust import extract_template_variables
///
/// # Basic usage
/// template = "{{ lease.property.name }} {{ lease.tenant.user.email }}"
/// vars = extract_template_variables(template)
/// # Returns: {"lease": ["property.name", "tenant.user.email"]}
///
/// # Empty template
/// vars = extract_template_variables("")
/// # Returns: {}
///
/// # Root variable (no path)
/// vars = extract_template_variables("{{ count }}")
/// # Returns: {"count": []}
///
/// # Malformed template
/// try:
///     vars = extract_template_variables("{% if x")
/// except ValueError as e:
///     print(f"Parse error: {e}")
/// ```
///
/// # Use Case
///
/// ```python
/// class LeaseView(LiveView):
///     template_string = '''
///         {% for lease in expiring_soon %}
///             {{ lease.property.name }}
///             {{ lease.tenant.user.email }}
///         {% endfor %}
///     '''
///
///     def mount(self, request):
///         # Extract required fields
///         vars = extract_template_variables(self.template_string)
///         # vars = {
///         #   'lease': ['property.name', 'tenant.user.email'],
///         #   'expiring_soon': []
///         # }
///
///         # Generate optimized query
///         self.expiring_soon = Lease.objects.select_related(
///             'property', 'tenant__user'
///         ).filter(end_date__lte=timezone.now() + timedelta(days=30))
/// ```
/// Path node for serializer field tree
#[derive(Debug, Clone)]
enum PathNode {
    Leaf,
    Object(std::collections::HashMap<String, PathNode>),
    /// The item paths, and one past the largest index any path names: a
    /// related manager's `all` read only by index is read as `all()[:upto]`
    /// (#3862 item 1).
    List(std::collections::HashMap<String, PathNode>, usize),
}

/// Convert serde_json::Value to Python object using PyO3
///
/// This is faster than serializing to JSON string and parsing back!
fn json_value_to_py(py: Python, value: &serde_json::Value) -> PyResult<Py<PyAny>> {
    match value {
        serde_json::Value::Null => Ok(py.None()),
        serde_json::Value::Bool(b) => Ok((*b).into_pyobject(py)?.to_owned().into_any().unbind()),
        serde_json::Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Ok(i.into_pyobject(py)?.to_owned().into_any().unbind())
            } else if let Some(f) = n.as_f64() {
                Ok(f.into_pyobject(py)?.to_owned().into_any().unbind())
            } else {
                Ok(py.None())
            }
        }
        serde_json::Value::String(s) => Ok(s.into_pyobject(py)?.to_owned().into_any().unbind()),
        serde_json::Value::Array(arr) => {
            let py_list = PyList::empty(py);
            for item in arr {
                py_list.append(json_value_to_py(py, item)?)?;
            }
            Ok(py_list.into())
        }
        serde_json::Value::Object(obj) => {
            let py_dict = PyDict::new(py);
            for (key, val) in obj {
                py_dict.set_item(key, json_value_to_py(py, val)?)?;
            }
            Ok(py_dict.into())
        }
    }
}

/// Serialize a QuerySet/list of Django objects based on field paths - FAST!
///
/// This is a Rust-based serializer that extracts only specified fields from Python objects,
/// bypassing Python's overhead for attribute access and JSON encoding.
///
/// Performance: 5-10x faster than Python json.dumps() with DjangoJSONEncoder
///
/// # Arguments
/// * `objects` - List of Python objects (Django model instances)
/// * `field_paths` - List of dot-separated paths (e.g., ["user.email", "active_leases.0.property.name"])
///
/// # Returns
/// Python list of dictionaries (not JSON string!)
///
/// # Example
/// ```python
/// from djust._rust import serialize_queryset
///
/// tenants = Tenant.objects.select_related('user').prefetch_related('active_leases__property')
/// paths = ['user.email', 'user.get_full_name', 'active_leases.0.property.name', 'phone']
/// result_list = serialize_queryset(tenants, paths)  # Returns Python list directly!
/// ```
#[pyfunction(name = "serialize_queryset", signature = (objects, field_paths, all_row_cap=None, keep_types=false))]
fn serialize_queryset_py(
    py: Python,
    objects: &Bound<'_, PyList>,
    field_paths: Vec<String>,
    all_row_cap: Option<usize>,
    keep_types: bool,
) -> PyResult<Py<PyList>> {
    guard_panic("serialize_queryset_py", move || {
        let rules = RowRules {
            cap: all_row_cap,
            keep_types,
        };
        // Parse paths into tree structure for efficient traversal. A path the
        // template reads whole AND walks into (`groups.all` next to
        // `groups.all.name`) is marked, because the tree alone cannot tell
        // `{% for g in u.groups.all %}` from `{{ u.groups.all.count }}` (#3788).
        let path_tree = build_field_tree(&with_whole_marks(&field_paths));

        // Create Python list to hold results
        let result_list = PyList::empty(py);

        // The serialization gate, resolved once for the whole queryset (#2685).
        let gate = resolve_attr_gate(py)?;
        let gate = gate.bind(py);

        // Iterate over objects
        for obj in objects.iter() {
            let serialized = serialize_object_with_paths(py, &obj, &path_tree, gate, rules)?;
            result_list.append(serialized)?;
        }

        Ok(result_list.into())
    })
}

/// Serialize entire context dict to JSON-compatible Python dict
///
/// Handles all Python types efficiently:
/// - Simple types (str, int, float, bool, None): pass through
/// - Lists/tuples: recursively serialize
/// - Dicts: recursively serialize
/// - Components: call .render() and wrap in {"render": ...} — unless `render`
///   carries `alters_data` / `do_not_call_in_templates` (`template_call_guard`)
/// - Django models: `model_to_dict` plus four fixed `get_*` methods, every name
///   held to the serialization gate (the floor) and every method to the same
///   call guard (#3778). Not used by any production path; see #3778.
/// - The walk is bounded (#3814): a container or model row it is already
///   inside of, or anything past `SERIALIZE_CONTEXT_MAX_DEPTH` levels, crosses
///   as `str(obj)`. A `render()` that returns a non-`str` does too.
/// - Django types (datetime, UUID): convert to strings
/// - `Decimal`: **converts to a float, not a string** (#2214). The branch below
///   intends a string and is dead, because `extract::<f64>()` above it honours
///   `Decimal.__float__`. So a `DecimalField` reaches the client as a binary
///   float and `Decimal('12345678901234567890.123456789')` arrives as
///   `1.2345678901234567e+19`. Documented here rather than fixed because the
///   one-line move regresses `{{ p|floatformat }}` and `{% if p > 10 %}` —
///   this value goes back into the TEMPLATE CONTEXT, not only onto the wire,
///   so it needs numeric semantics as well as precision. Tracked in #2214 and
///   pinned by `python/tests/test_dead_special_case_converters_2214.py`.
#[pyfunction(name = "serialize_context")]
fn serialize_context_py(py: Python, context: &Bound<'_, PyDict>) -> PyResult<Py<PyDict>> {
    guard_panic("serialize_context_py", move || {
        let result_dict = PyDict::new(py);

        // Snapshotted before recursing (#2510, round 4) — same shape as
        // every other site this bug class was found in.
        let pairs: Vec<(Bound<'_, PyAny>, Bound<'_, PyAny>)> = context.iter().collect();
        let mut walk = SerializeWalk::default();
        for (key, value) in pairs {
            let key_str: String = key.extract()?;
            let serialized_value = serialize_nested(py, &value, &mut walk)?;
            result_dict.set_item(key_str, serialized_value)?;
        }

        Ok(result_dict.into())
    })
}

/// How many levels [`serialize_python_value`] descends before an element crosses as `str(obj)`
/// instead (#3814). A level is one container, one model, or one model's dict, so a hop through a
/// related manager (model -> its dict -> the manager's list -> the next model) is three.
///
/// The all-fields model arm has no field paths to bound it, so a RELATION is unbounded: with
/// `Person.friends = ManyToManyField("self")` and A <-> B, `model_to_dict(a)` holds `[b]`, whose
/// `model_to_dict` holds `[a']` (a FRESH instance each time, so no identity check ends it), and the
/// recursion ran until the stack overflowed (`Fatal Python error: Segmentation fault`, which
/// `guard_panic` cannot catch: it is the process's stack, not a panic). A cycle is ended by
/// [`SerializeWalk`]; this ceiling is what bounds a chain of DISTINCT rows (a long `next` link).
/// It is sized by frame cost, not by data: far below `djust_core::MAX_CONVERSION_DEPTH` (1000,
/// CPython's own `repr` limit), because a level here carries a `String`, a `Vec` and a Python
/// call's worth of locals, and nothing a context holds is meant to nest related rows this deep.
const SERIALIZE_CONTEXT_MAX_DEPTH: usize = 128;

/// What a [`SerializeWalk`] remembers about an object it is inside of.
#[derive(PartialEq)]
enum WalkKey {
    /// A list or dict, by address: a container that holds itself is the same object.
    Container(usize),
    /// A model row, by class and primary key: a relation hands back a FRESH instance of the row
    /// it came from, so the address says nothing and the row is what repeats.
    Row(usize, String),
}

/// The objects [`serialize_python_value`] is currently inside of, and how deep it is (#3814).
#[derive(Default)]
struct SerializeWalk {
    inside: Vec<WalkKey>,
    depth: usize,
}

/// [`serialize_python_value`] one level down, or `str(value)` when going down is unsafe: past
/// [`SERIALIZE_CONTEXT_MAX_DEPTH`], or into a container the walk is already inside of (a list that
/// holds itself). Every recursive step goes through here, so no arm can forget the check (#1646).
fn serialize_nested(
    py: Python,
    value: &Bound<'_, PyAny>,
    walk: &mut SerializeWalk,
) -> PyResult<Py<PyAny>> {
    // Lists and dicts only: a tuple cannot hold itself without a list or dict in between, and those
    // are tracked, so a cycle through a tuple is ended at the container that closes it.
    let key = (value.cast::<PyList>().is_ok() || value.cast::<PyDict>().is_ok())
        .then(|| WalkKey::Container(value.as_ptr() as usize));
    if walk.depth >= SERIALIZE_CONTEXT_MAX_DEPTH
        || key.as_ref().is_some_and(|k| walk.inside.contains(k))
    {
        let str_repr = value.str()?.to_string();
        return Ok(str_repr.into_pyobject(py)?.to_owned().into_any().unbind());
    }
    walk.depth += 1;
    let pushed = key.is_some();
    if let Some(key) = key {
        walk.inside.push(key);
    }
    let out = serialize_python_value(py, value, walk);
    if pushed {
        walk.inside.pop();
    }
    walk.depth -= 1;
    out
}

/// The model row `value` is, as a [`WalkKey`]: its class and its primary key (its address when it
/// has none, an unsaved row).
fn row_key(value: &Bound<'_, PyAny>) -> WalkKey {
    let class = value.get_type().as_ptr() as usize;
    match value.getattr("pk") {
        Ok(pk) if !pk.is_none() => match pk.str() {
            Ok(text) => WalkKey::Row(class, text.to_string()),
            Err(_) => WalkKey::Container(value.as_ptr() as usize),
        },
        _ => WalkKey::Container(value.as_ptr() as usize),
    }
}

/// Recursively serialize a Python value to JSON-compatible form. Recurse through
/// [`serialize_nested`], never by calling this directly: it is what keeps the walk bounded (#3814).
fn serialize_python_value(
    py: Python,
    value: &Bound<'_, PyAny>,
    walk: &mut SerializeWalk,
) -> PyResult<Py<PyAny>> {
    // Fast path: None
    if value.is_none() {
        return Ok(py.None());
    }

    // Get type name for special type handling
    let type_name = value
        .get_type()
        .name()
        .map_or("unknown".to_string(), |s| s.to_string());

    // IMPORTANT: Check compound types (List, Tuple, Dict) BEFORE simple types!
    // Otherwise extract::<String>() will convert them to string repr

    // Lists and tuples: recursively serialize
    if let Ok(list) = value.cast::<PyList>() {
        let raw: Vec<Bound<'_, PyAny>> = list.iter().collect();
        let result_list = PyList::empty(py);
        for item in raw {
            let serialized = serialize_nested(py, &item, walk)?;
            result_list.append(serialized)?;
        }
        return Ok(result_list.into());
    }

    if let Ok(tuple) = value.cast::<PyTuple>() {
        let raw: Vec<Bound<'_, PyAny>> = tuple.iter().collect();
        let result_list = PyList::empty(py);
        for item in raw {
            let serialized = serialize_nested(py, &item, walk)?;
            result_list.append(serialized)?;
        }
        return Ok(result_list.into());
    }

    // Dicts: recursively serialize. Snapshotted before recursing (#2510,
    // round 4) — same shape as every other site this bug class was found in.
    if let Ok(dict) = value.cast::<PyDict>() {
        let pairs: Vec<(Bound<'_, PyAny>, Bound<'_, PyAny>)> = dict.iter().collect();
        let result_dict = PyDict::new(py);
        for (k, v) in pairs {
            let key_str: String = k.extract()?;
            let serialized = serialize_nested(py, &v, walk)?;
            result_dict.set_item(key_str, serialized)?;
        }
        return Ok(result_dict.into());
    }

    // Django QuerySet: Convert to list which triggers JIT serialization
    if type_name == "QuerySet" {
        // Call list() on the QuerySet to force evaluation
        if let Ok(list_fn) = py.eval(c"list", None, None) {
            if let Ok(as_list) = list_fn.call1((value,)) {
                return serialize_nested(py, &as_list, walk);
            }
        }
    }

    // Fast path: Simple types (str, int, float, bool)
    // These must come AFTER compound types to avoid converting them to strings
    if let Ok(s) = value.extract::<String>() {
        return Ok(s.into_pyobject(py)?.to_owned().into_any().unbind());
    }
    // BOOL BEFORE INT (#2212). PyO3 0.29 extracts a Python `True` as `i64` `1`
    // (its own `test_i64_bool` asserts this), so with the integer arm first the
    // bool arm below was DEAD CODE and `serialize_context({"flag": True})`
    // returned `1`. `serialize_context` is a public `#[pyfunction]` feeding JIT
    // state serialization, so that reached the client as `1`/`0` — client code
    // doing `x === true` sees false, and after #2203 a `Value::Integer(1)`
    // renders `1` where a `Value::Bool(true)` renders `True`.
    //
    // SIX functions in this workspace extract both types — not the three
    // #2212 was filed claiming. The other five already check bool first, but
    // enumerating them by hand missed half, which is why the guard is
    // structural: `python/tests/test_bool_before_int_converters_2212.py`
    // sweeps every `fn` and pins the exact set. One invariant, six
    // implementations, and a dead `if let` arm is not a compile error — #1646.
    if let Ok(b) = value.extract::<bool>() {
        return Ok(b.into_pyobject(py)?.to_owned().into_any().unbind());
    }
    if let Ok(i) = value.extract::<i64>() {
        return Ok(i.into_pyobject(py)?.to_owned().into_any().unbind());
    }
    // DECIMAL BEFORE FLOAT (#2214), the same shape as BOOL BEFORE INT above and
    // the second instance of that class. `extract::<f64>()` goes through
    // `PyFloat_AsDouble`, which honours `Decimal.__float__`, so the
    // `type_name == "Decimal"` branch further down was DEAD CODE and every
    // Decimal reached the client as a binary double —
    // `Decimal('12345678901234567890.123456789')` as `1.2345678901234567e+19`.
    // `DecimalField` is Django's money type; a binary double is what it exists
    // to avoid.
    //
    // Emitting `str(value)` matches `DjangoJSONEncoder.default`, so the value
    // arrives as a JSON string with its digits intact. That is a wire-format
    // change for clients doing arithmetic on it — a JSON *number* cannot carry
    // the precision, so there is no version of this fix that keeps both.
    if djust_core::is_decimal(value) {
        let str_repr = value.str()?.to_string();
        return Ok(str_repr.into_pyobject(py)?.to_owned().into_any().unbind());
    }
    if let Ok(f) = value.extract::<f64>() {
        return Ok(f.into_pyobject(py)?.to_owned().into_any().unbind());
    }

    // Components: Check if object has 'render' method.
    //
    // The call is made under `template_call_guard`, the one statement of
    // Django's `alters_data` / `do_not_call_in_templates` rule (#3772), so a
    // `render` that carries either marker is NOT called and the value falls
    // through to the arms below (a model, else `str()`), exactly as a template
    // walking to that callable would leave it alone (#3778). The name is fixed,
    // not template-chosen, but this entry point accepts any object a caller
    // hands it, and `render` is a common name for a method that writes.
    if value.hasattr("render")? {
        // Call .render() method
        let render_method = value.getattr("render")?;
        if render_method.is_callable() && djust_core::template_call_guard(&render_method).may_call()
        {
            match render_method.call0() {
                Ok(rendered) => {
                    // Wrap in {"render": ...} dict. A `render()` that returns something other than
                    // a `str` (an int, a list, `None`) is a render that did not produce markup:
                    // it falls back to `str(value)` exactly as a raising one does, and does NOT
                    // raise `TypeError` out of this function (#3814).
                    if let Ok(rendered_str) = rendered.extract::<String>() {
                        let wrapper = PyDict::new(py);
                        wrapper.set_item("render", rendered_str)?;
                        return Ok(wrapper.into());
                    }
                    let str_repr = value.str()?.to_string();
                    return Ok(str_repr.into_pyobject(py)?.to_owned().into_any().unbind());
                }
                Err(_) => {
                    // Render failed, fallback to str()
                    let str_repr = value.str()?.to_string();
                    return Ok(str_repr.into_pyobject(py)?.to_owned().into_any().unbind());
                }
            }
        }
    }

    // Django date/time types: convert to ISO strings
    // Check for common Django/Python datetime types
    if type_name == "datetime" || type_name == "date" || type_name == "time" {
        if let Ok(isoformat) = value.call_method0("isoformat") {
            let iso_str: String = isoformat.extract()?;
            return Ok(iso_str.into_pyobject(py)?.to_owned().into_any().unbind());
        }
    }

    // UUID: convert to string. Decimal is handled ABOVE, before the numeric
    // extracts — leaving it here made it unreachable (#2214). UUID is safe here
    // only because it is not float-convertible, which is why the same bug did
    // not affect it.
    if type_name == "UUID" {
        let str_repr = value.str()?.to_string();
        return Ok(str_repr.into_pyobject(py)?.to_owned().into_any().unbind());
    }

    // Django model instances: serialize to dict using model_to_dict + methods.
    //
    // Every name that leaves here goes through the serialization gate
    // (`resolve_attr_gate` -> `emittable_names`), the same chokepoint the
    // queryset serializer asks, and every method is called only if
    // `template_call_guard` allows it (#3778). Before this, `model_to_dict`
    // shipped `password`, `is_superuser` and `is_staff` of a `User` verbatim —
    // the floor `serialize_queryset` and the eager channels hold (#2685, #2614)
    // — and the four `get_*` methods ran whatever they carried. Fail CLOSED: if
    // the gate cannot be resolved the model falls through to `str()` rather
    // than shipping ungated fields (the queryset serializer's own rule).
    if value.hasattr("_meta")? {
        if let Some(serialized) = serialize_model_gated(py, value, walk) {
            return serialized;
        }
    }

    // Fallback: convert to string representation
    let str_repr = value.str()?.to_string();
    Ok(str_repr.into_pyobject(py)?.to_owned().into_any().unbind())
}

/// The model arm of [`serialize_python_value`] (#3778): `model_to_dict` plus the
/// four fixed `get_*` methods, each name held to the serialization gate and each
/// method to `template_call_guard`.
///
/// `None` means "this arm did not apply" (no gate, no `model_to_dict`, an
/// unreadable dict) and the caller falls through to `str()` — never to an
/// ungated dict. A name the gate refuses is dropped from the dict, as the
/// queryset serializer drops it; a method that is refused, or raises, is simply
/// absent. Nothing here logs an exception (ADR-038).
///
/// A row the walk is already inside of (the other end of a symmetrical relation, a
/// `ManyToManyField("self")` that comes back to where it started) is also "did not apply": it
/// crosses as `str(row)`, and it is checked BEFORE `model_to_dict` runs, which is the query that
/// would fetch the next ring of the cycle (#3814).
fn serialize_model_gated(
    py: Python,
    value: &Bound<'_, PyAny>,
    walk: &mut SerializeWalk,
) -> Option<PyResult<Py<PyAny>>> {
    // Called with these names, in this order, only when permitted. Specific,
    // known get_* methods: calling every get_* method can recurse forever.
    const METHODS: [&str; 4] = [
        "get_full_name",
        "get_short_name",
        "get_absolute_url",
        "get_username",
    ];

    let row = row_key(value);
    if walk.inside.contains(&row) {
        return None;
    }
    let gate = resolve_attr_gate(py).ok()?;
    let model_to_dict = py
        .import("django.forms.models")
        .ok()?
        .getattr("model_to_dict")
        .ok()?;
    let model_dict = model_to_dict.call1((value,)).ok()?;
    let result_dict = model_dict.cast::<PyDict>().ok()?;

    // Snapshot before mutating (#2510): the keys are removed below.
    let field_names: Vec<String> = result_dict
        .keys()
        .iter()
        .filter_map(|k| k.extract::<String>().ok())
        .collect();
    let mut names: Vec<&str> = field_names.iter().map(String::as_str).collect();
    names.extend(METHODS);
    let permitted = permitted_among(py, value, &names, gate.bind(py)).ok()?;

    for name in &field_names {
        if !permitted.contains(name) {
            let _ = result_dict.del_item(name);
        }
    }
    for method_name in METHODS {
        if !permitted.contains(method_name) {
            continue;
        }
        if let Ok(attr) = value.getattr(method_name) {
            if attr.is_callable() && djust_core::template_call_guard(&attr).may_call() {
                if let Ok(result) = attr.call0() {
                    // Convert result to string to avoid recursive serialization
                    if let Ok(result_str) = result.str() {
                        let _ = result_dict.set_item(method_name, result_str);
                    }
                }
            }
        }
    }

    // Recursively serialize the enhanced dict, with this row marked as one the walk is inside of.
    walk.inside.push(row);
    let serialized = serialize_nested(py, result_dict.as_any(), walk);
    walk.inside.pop();
    Some(serialized)
}

/// Build a tree structure from flat field paths for efficient nested traversal
fn build_field_tree(paths: &[String]) -> std::collections::HashMap<String, PathNode> {
    let mut root = std::collections::HashMap::new();
    for path in paths {
        add_path_to_tree(&mut root, path);
    }
    root
}

/// Helper to add a path to an existing tree
fn add_path_to_tree(tree: &mut std::collections::HashMap<String, PathNode>, path: &str) {
    let parts: Vec<&str> = path.split('.').collect();
    add_parts_to_tree(tree, &parts);
}

/// Add `parts` under `tree`. A numeric segment after a name makes that name a
/// list ([`PathNode::List`]) whose items take the rest, at ANY depth: the rest
/// can hold another index (`all.0.permission_set.all.3.codename`, #3862).
///
/// A relation's `all` read both by index and otherwise (`all.0.name` beside
/// `all.__len__` or `all.name`) is read as full rows: the index is dropped and
/// the item paths merge into the `all` node, as the extractor does and as the
/// Python codegen's `_build_path_tree` does (#3862). Any other shape mismatch
/// skips the path.
fn add_parts_to_tree(tree: &mut std::collections::HashMap<String, PathNode>, parts: &[&str]) {
    use std::collections::HashMap;

    let Some((part, rest)) = parts.split_first() else {
        return;
    };
    let entry_name = (*part).to_string();
    if let Some(index) = rest.first().and_then(|next| next.parse::<usize>().ok()) {
        let upto = index.saturating_add(1);
        let entry = tree
            .entry(entry_name)
            .or_insert_with(|| PathNode::List(HashMap::new(), upto));
        if matches!(entry, PathNode::Leaf) {
            *entry = PathNode::List(HashMap::new(), upto);
        }
        match entry {
            PathNode::List(nested, bound) => {
                *bound = (*bound).max(upto);
                add_parts_to_tree(nested, &rest[1..]);
            }
            PathNode::Object(nested) if *part == "all" => add_parts_to_tree(nested, &rest[1..]),
            _ => {}
        }
        return;
    }
    if rest.is_empty() {
        tree.entry(entry_name).or_insert(PathNode::Leaf);
        return;
    }
    let entry = tree
        .entry(entry_name)
        .or_insert_with(|| PathNode::Object(HashMap::new()));
    if matches!(entry, PathNode::Leaf) {
        *entry = PathNode::Object(HashMap::new());
    }
    if *part == "all" {
        if let PathNode::List(nested, _) = entry {
            *entry = PathNode::Object(std::mem::take(nested));
        }
    }
    if let PathNode::Object(nested) = entry {
        add_parts_to_tree(nested, rest);
    }
}

/// Resolve the serialization gate — `djust.optimization.codegen.emittable_names`,
/// the ONE per-attribute authority (`DjangoJSONEncoder._attr_is_serializable`)
/// every other channel calls (#2685 / #2614).
///
/// Before #2685 this serializer did a bare `obj.getattr(name)` with no floor at
/// all, so a QuerySet in the context (`self.users = User.objects.all()` +
/// `{{ u.password }}`) shipped the password hash on the GET response and in the
/// WS mount/patch frames — the Python codegen fallback only fires when Rust
/// returns FEWER keys than expected, which a plain field never trips.
///
/// Resolved once per `serialize_queryset` call and threaded through the
/// recursion; an import failure propagates, so the Python caller falls back to
/// `normalize_django_value` (itself gated) rather than shipping ungated rows.
fn resolve_attr_gate(py: Python) -> PyResult<Py<PyAny>> {
    Ok(py
        .import("djust.optimization.codegen")?
        .getattr("emittable_names")?
        .unbind())
}

/// The subset of *tree*'s keys the gate permits for *obj*. Set-at-a-time: one
/// Python call per OBJECT LEVEL, not per attribute, so the per-model denylist /
/// allowlist / opt-out sets (and the `settings` read behind them) resolve once.
///
/// `tree` is a `HashMap`, so these names arrive in an order that differs per
/// instance. That is fine and deliberately not sorted here: the gate memoizes
/// on the SET of names (`_GATE_CACHE`), precisely so no caller's iteration
/// order can thrash it. Sorting as well would be a second mechanism covering
/// the same half, which no test could then tell apart from the first (#2233).
fn gated_names(
    py: Python,
    obj: &Bound<'_, PyAny>,
    tree: &std::collections::HashMap<String, PathNode>,
    gate: &Bound<'_, PyAny>,
) -> PyResult<std::collections::HashSet<String>> {
    let names: Vec<&str> = tree
        .keys()
        .map(|k| k.as_str())
        .filter(|k| *k != WHOLE_MARK && *k != ROW_TEXT_KEY && *k != LENGTH_KEY)
        .collect();
    permitted_among(py, obj, &names, gate)
}

/// The subset of *names* the gate permits for *obj* — the one place the gate
/// is called and its answer read, shared by the queryset serializer
/// ([`gated_names`], keyed by a path tree) and the model arm of
/// `serialize_python_value`, keyed by a field/method name list (#3778). Two
/// callers of one gate, one implementation (#1646).
fn permitted_among(
    py: Python,
    obj: &Bound<'_, PyAny>,
    names: &[&str],
    gate: &Bound<'_, PyAny>,
) -> PyResult<std::collections::HashSet<String>> {
    let permitted = gate.call1((obj, PyTuple::new(py, names)?))?;
    let mut out = std::collections::HashSet::new();
    for name in names.iter().copied() {
        if permitted.contains(name)? {
            out.insert(name.to_string());
        }
    }
    Ok(out)
}

/// What a template's `.all` step iterates, for a path that names `all` (#3777).
///
/// `{% for g in u.groups.all %}{{ g.name }}{% endfor %}` extracts as the paths
/// `groups.all` and `groups.all.name`: `all` is the related manager's METHOD,
/// not a field. This serializer walks the path tree with `getattr`, so before
/// this helper existed it handed the bound method `all` to the nested walk,
/// found no `name` on a method, and shipped `{"groups": {"all": {}}}` — the
/// loop ran over an empty dict and rendered nothing. The leaf spelling
/// (`{{ u.groups.all|length }}`) shipped the QuerySet's `repr` as a string.
///
/// The Python codegen twin has always iterated it
/// (`optimization/codegen.py`, the `attr_name == "all"` branch), which is why
/// a `list[Model]` rendered the names and a QuerySet did not (#1646). The
/// caller's key-count fallback to that codegen never fires, because the
/// `groups` key IS present.
///
/// What a call to `all` came to.
enum CalledAll<'py> {
    /// `template_call_guard` refused: the name is OMITTED, as the leaf arm
    /// omits a refused callable, so the sidecar walk (which refuses the same
    /// callables) answers instead.
    Refused,
    /// `all` raised one of the two exceptions the codegen twin swallows
    /// (`TypeError`, `AttributeError`): an empty relation, not an error.
    Empty,
    /// What `all()` returned — a QuerySet for a related manager.
    Called(Bound<'py, PyAny>),
}

/// Call `value` (an `all` method) under the one call guard.
///
/// Errors follow the codegen (`_generate_nested_access` catches
/// `(TypeError, AttributeError)` and nothing else): a `TypeError` /
/// `AttributeError` (an `all` that takes arguments) is an empty list, and ANY
/// OTHER exception — a database error mid-evaluation,
/// `SynchronousOnlyOperation` — PROPAGATES. It reaches the caller's
/// `[JIT ERROR]` handler, which logs it through the exposure diagnostics and
/// falls back to the generic serializer, rather than rendering a user with no
/// groups or permissions and saying nothing (#3777 review). This function
/// never logs an exception itself (ADR-038).
fn call_all<'py>(value: &Bound<'py, PyAny>) -> PyResult<CalledAll<'py>> {
    if !djust_core::template_call_guard(value).may_call() {
        return Ok(CalledAll::Refused);
    }
    match value.call0() {
        Ok(queryset) => Ok(CalledAll::Called(queryset)),
        Err(err) if codegen_swallows(value.py(), &err) => Ok(CalledAll::Empty),
        Err(err) => Err(err),
    }
}

/// How [`serialize_queryset_py`] builds its rows.
#[derive(Clone, Copy)]
struct RowRules {
    /// At most this many rows are read per called `all` (#3788).
    cap: Option<usize>,
    /// Keep a `Decimal` as it is, for rows that are only rendered.
    /// A LiveView's rows are state that goes to the client, so there they are text.
    keep_types: bool,
}

/// The rows a called `all` yields, at most `cap` of them (#3788).
///
/// A related manager's `all()` is an UNEVALUATED QuerySet, and iterating it
/// loads the whole relation: `{{ u.groups.all.0.name }}` over 60,000 rows
/// built 60,000 model instances for one name (0.75 s against Django's
/// `LIMIT 1`). With a cap the read is `qs[:cap + 1]` — a SQL `LIMIT` on an
/// unevaluated QuerySet, a slice of the result cache on a prefetched one — so
/// the cost is bounded by the cap, not by the relation. One row past the cap is
/// read only to learn the relation was longer; it is dropped, and the
/// truncation is logged (a template still gets every row up to the cap).
fn capped_rows<'py>(
    queryset: &Bound<'py, PyAny>,
    cap: Option<usize>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let py = queryset.py();
    let Some(cap) = cap else {
        return queryset
            .try_iter()
            .and_then(|iterator| iterator.collect::<PyResult<Vec<_>>>());
    };
    let limit = cap.saturating_add(1);
    let window = queryset
        .get_item(pyo3::types::PySlice::new(
            py,
            0,
            isize::try_from(limit).unwrap_or(isize::MAX),
            1,
        ))
        .unwrap_or_else(|_| queryset.clone());
    let mut rows = window
        .try_iter()
        .and_then(|iterator| iterator.take(limit).collect::<PyResult<Vec<_>>>())?;
    if rows.len() > cap {
        rows.truncate(cap);
        warn_rows_capped(py, cap);
    }
    Ok(rows)
}

/// [`capped_rows`] with the codegen's error rule: a `TypeError` /
/// `AttributeError` while reading the rows is an empty relation, anything else
/// propagates (#3777 review).
fn capped_rows_or_empty<'py>(
    queryset: &Bound<'py, PyAny>,
    cap: Option<usize>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    match capped_rows(queryset, cap) {
        Err(err) if codegen_swallows(queryset.py(), &err) => Ok(Vec::new()),
        other => other,
    }
}

/// Say that a relation was longer than the cap (#3788). A plain warning with
/// the cap as its only argument — no exception, no row data (ADR-038).
fn warn_rows_capped(py: Python<'_>, cap: usize) {
    let logged = py
        .import("logging")
        .and_then(|logging| logging.getattr("getLogger"))
        .and_then(|get_logger| get_logger.call1(("djust.optimization.codegen",)))
        .and_then(|logger| {
            logger.call_method1(
                "warning",
                (
                    "A related manager's .all read by the queryset serializer has more than %s rows; only the first %s are sent. Raise DJUST_CONFIG['queryset_all_row_cap'] (0 disables it), read .count / .first / .exists, or paginate.",
                    cap,
                    cap,
                ),
            )
        });
    drop(logged);
}

/// The rows `all()[:upto]` yields, for an `all` the template reads only by
/// index (`{{ u.groups.all.0.name }}`, #3862 item 1): a SQL `LIMIT` on an
/// unevaluated QuerySet, a slice of the result cache on a prefetched one, so
/// the cost is the index read, not the relation. Never past the row cap, and
/// nothing is logged: the template reads no row past `upto`. `None` when the
/// call guard refused; errors as in [`call_all`].
fn called_all_rows_upto<'py>(
    value: &Bound<'py, PyAny>,
    upto: usize,
    cap: Option<usize>,
) -> PyResult<Option<Vec<Bound<'py, PyAny>>>> {
    let queryset = match call_all(value)? {
        CalledAll::Refused => return Ok(None),
        CalledAll::Empty => return Ok(Some(Vec::new())),
        CalledAll::Called(queryset) => queryset,
    };
    let py = queryset.py();
    let bound = cap.map_or(upto, |cap| upto.min(cap));
    let window = queryset
        .get_item(pyo3::types::PySlice::new(
            py,
            0,
            isize::try_from(bound).unwrap_or(isize::MAX),
            1,
        ))
        .unwrap_or_else(|_| queryset.clone());
    match window
        .try_iter()
        .and_then(|iterator| iterator.take(bound).collect::<PyResult<Vec<_>>>())
    {
        Err(err) if codegen_swallows(py, &err) => Ok(Some(Vec::new())),
        other => other.map(Some),
    }
}

/// `[None] * n` for an `all` the template reads only for its length or
/// truthiness (`{{ u.groups.all|length }}`, `{% if u.groups.all %}`; the
/// extractor files `groups.all.__len__`, #3862 item 3). `n` is the QuerySet's
/// `count()`, which a prefetched relation answers from its cache with no query,
/// so no row is turned into text: `str(row)` per row was the cost before, and a
/// `__str__` that reads a relation ran a query per row. Bounded by the row cap
/// like every other `all` read (logged when it bites). An `all` that is not a
/// QuerySet (a model method returning a list) is counted by its rows. Errors as
/// in [`call_all`].
fn all_length_placeholders(
    py: Python,
    queryset: &Bound<'_, PyAny>,
    cap: Option<usize>,
) -> PyResult<Py<PyAny>> {
    let count = if is_django_queryset(queryset) {
        match queryset
            .call_method0("count")
            .and_then(|count| count.extract::<usize>())
        {
            Ok(count) => count,
            Err(err) if codegen_swallows(py, &err) => 0,
            Err(err) => return Err(err),
        }
    } else {
        capped_rows_or_empty(queryset, cap)?.len()
    };
    let shipped = match cap {
        Some(cap) if count > cap => {
            warn_rows_capped(py, cap);
            cap
        }
        _ => count,
    };
    Ok(PyList::new(py, (0..shipped).map(|_| py.None()))?
        .into_any()
        .unbind())
}

/// Is the `all` node read for its length only (its one child is [`LENGTH_KEY`])?
fn all_is_read_for_length(nested: &std::collections::HashMap<String, PathNode>) -> bool {
    nested.len() == 1 && nested.contains_key(LENGTH_KEY)
}

/// The exceptions the Python codegen twin swallows around a `.all()` step.
fn codegen_swallows(py: Python<'_>, err: &PyErr) -> bool {
    err.is_instance_of::<pyo3::exceptions::PyTypeError>(py)
        || err.is_instance_of::<pyo3::exceptions::PyAttributeError>(py)
}

/// Is `value` a Django `QuerySet` — or any subclass of it?
///
/// An `isinstance`, not a class-name test: `SomeQS.as_manager()` and a related
/// manager's `all()` hand back the model's OWN queryset class, whose name is
/// not `QuerySet`, and the name test left `|length`, `{% if %}` and `|join`
/// wrong for exactly those (#3777 review).
fn is_django_queryset(value: &Bound<'_, PyAny>) -> bool {
    value
        .py()
        .import("django.db.models")
        .and_then(|m| m.getattr("QuerySet"))
        .and_then(|cls| value.is_instance(&cls))
        .unwrap_or(false)
}

/// `value` as a list when it is a QuerySet (the result of a called `all`),
/// otherwise unchanged (#3777). The template named the relation whole
/// (`{{ u.groups.all|length }}`, `{% if u.groups.all %}`), so every row is
/// wanted, and a QuerySet is neither a list nor a tuple to
/// [`queryset_template_value`]. Errors as in [`call_all`]: the codegen's two
/// are tolerated (the value stays as it is), anything else propagates.
fn called_all_to_list<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    cap: Option<usize>,
) -> PyResult<Bound<'py, PyAny>> {
    if !is_django_queryset(value) {
        return Ok(value.clone());
    }
    let rows = capped_rows(value, cap).and_then(|rows| PyList::new(py, rows));
    match rows {
        Ok(list) => Ok(list.into_any()),
        Err(err) if codegen_swallows(py, &err) => Ok(value.clone()),
        Err(err) => Err(err),
    }
}

/// A row a called `all` yielded, serialized under `tree`. A dict / list / tuple
/// row (a model METHOD named `all` that returns plain data) carries data keys,
/// not model attributes, so it is preserved whole exactly as the sibling arm
/// preserves such an attribute value; anything else is walked and gated
/// (#3777 review).
fn serialize_all_row(
    py: Python,
    row: &Bound<'_, PyAny>,
    tree: &std::collections::HashMap<String, PathNode>,
    gate: &Bound<'_, PyAny>,
    rules: RowRules,
) -> PyResult<Py<PyAny>> {
    if row.is_instance_of::<PyDict>()
        || row.is_instance_of::<PyList>()
        || row.is_instance_of::<PyTuple>()
    {
        queryset_template_value(row, 0, rules.keep_types)
    } else {
        serialize_object_with_paths(py, row, tree, gate, rules)
    }
}

/// The path-tree key that records a node's own name is ALSO read whole (#3788).
/// It is never an attribute: [`gated_names`] drops it, so no walk reads it.
const WHOLE_MARK: &str = "__djust_whole__";

/// The path a template reads a row's TEXT through when it reads the row whole
/// AND by field (`{{ u }}{{ u.pk }}`, #3911): the extractor files
/// `djust_templates::parser::ROW_TEXT_PATH`, and the row carries `str(row)`
/// under it, the key the renderer prints a serialized object by. Never an
/// attribute read: [`gated_names`] drops it.
const ROW_TEXT_KEY: &str = djust_templates::parser::ROW_TEXT_PATH;

/// The path a template reads only the LENGTH of a relation's `all` through
/// (`groups.all.__len__`, #3862 item 3): the extractor files
/// `djust_templates::parser::LENGTH_PATH`, and the `all` ships as that many
/// `None`s ([`all_length_placeholders`]). Never an attribute read.
const LENGTH_KEY: &str = djust_templates::parser::LENGTH_PATH;

/// The QuerySet methods a template can chain after `.all`.
const ALL_CHAIN_METHODS: [&str; 4] = ["count", "exists", "first", "last"];

/// `paths` plus a [`WHOLE_MARK`] child under every `…all` path that the template
/// reads whole as well as walks into (#3788), and under every path it reads whole
/// and through a QuerySet method (`siblings` beside `siblings.count`): that can be
/// a method that returns a QuerySet.
///
/// `{% for g in u.groups.all %}{{ g.name }}{% endfor %}` extracts as
/// `groups.all` and `groups.all.name`; `{{ u.groups.all.count }}` extracts as
/// `groups.all.count` alone. The tree built from those is the same shape (an
/// `all` node with a `count` child), so without this mark a template that
/// loops over the rows and ALSO prints their count would be indistinguishable
/// from one that prints only the count. A path whose next segment is an index
/// is not marked: `build_field_tree` already turns that node into a list.
fn with_whole_marks(paths: &[String]) -> Vec<String> {
    let known: std::collections::HashSet<&str> = paths.iter().map(|p| p.as_str()).collect();
    let mut marks: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
    for path in paths {
        let mut end = 0;
        for segment in path.split('.') {
            end += segment.len();
            if end < path.len() {
                let prefix = &path[..end];
                let next = path[end + 1..].split('.').next().unwrap_or("");
                let marked = matches!(segment, "all" | "first" | "last")
                    || ALL_CHAIN_METHODS.contains(&next);
                if marked && known.contains(prefix) && next.parse::<usize>().is_err() {
                    marks.insert(format!("{prefix}.{WHOLE_MARK}"));
                }
            }
            end += 1;
        }
    }
    let mut out = paths.to_vec();
    out.extend(marks);
    out
}

/// Does the template read `all` ONLY through QuerySet methods
/// (`u.groups.all.count`, `.all.first.name`, `.all.exists`) — and is that
/// reading unambiguous for these rows? (#3788)
///
/// The tree cannot say whether `count` is `qs.count()` or the `count` FIELD of
/// a row in `{% for i in o.items.all %}{{ i.count }}`: both extract to
/// `items.all.count`. It is a method read only when nothing else about the
/// node asks for rows — the relation is not read whole ([`WHOLE_MARK`]), every
/// child is a QuerySet method name, and the row model has no attribute of that
/// name. Otherwise the node stays a list of rows, as it was.
fn all_is_read_through_methods(
    queryset: &Bound<'_, PyAny>,
    nested: &std::collections::HashMap<String, PathNode>,
) -> bool {
    if nested.is_empty()
        || nested.contains_key(WHOLE_MARK)
        || !nested
            .keys()
            .all(|name| ALL_CHAIN_METHODS.contains(&name.as_str()))
        || !is_django_queryset(queryset)
    {
        return false;
    }
    let Ok(model) = queryset.getattr("model") else {
        return false;
    };
    nested
        .keys()
        .all(|name| !model.hasattr(name.as_str()).unwrap_or(true))
}

/// `{"count": 2, "exists": true, "first": {...}}` for an `all` the template
/// reads through QuerySet methods (#3788).
///
/// Each method runs on the QuerySet `all()` returned, so Django's own SQL
/// applies: `count` is `COUNT(*)` (or the length of a prefetched cache),
/// `exists` is `EXISTS`, `first` / `last` read ONE row. The relation is never
/// materialized. Every method goes through the one call guard like `all`
/// itself, and a `first` / `last` row goes through the serialization gate like
/// any other row.
fn serialize_all_methods(
    py: Python,
    queryset: &Bound<'_, PyAny>,
    nested: &std::collections::HashMap<String, PathNode>,
    gate: &Bound<'_, PyAny>,
    rules: RowRules,
) -> PyResult<Py<PyAny>> {
    let out = PyDict::new(py);
    for (name, node) in nested {
        let Ok(method) = queryset.getattr(name.as_str()) else {
            continue;
        };
        if !djust_core::template_call_guard(&method).may_call() {
            continue;
        }
        let value = match method.call0() {
            Ok(value) => value,
            Err(err) if codegen_swallows(py, &err) => continue,
            Err(err) => return Err(err),
        };
        if value.is_none() {
            out.set_item(name, py.None())?;
            continue;
        }
        let shipped = match node {
            PathNode::Object(row_tree) if name == "first" || name == "last" => {
                method_row_value(py, &value, row_tree, gate, rules)?
            }
            _ => queryset_template_value(&value, 0, rules.keep_types)?,
        };
        out.set_item(name, shipped)?;
    }
    Ok(out.into_any().unbind())
}

/// The row a `first` / `last` returned, taken by `row_tree` (#3788, #4326).
///
/// `{{ u.groups.all.first }}` beside `{{ u.groups.all.first.name }}` reads the
/// row whole AND by field. A dict prints as its repr, so the row carries the
/// text a serialized model carries for that: `__str__` (Display renders a dict
/// that has one as that text). The codegen twin is `method_row_value`.
fn method_row_value(
    py: Python,
    value: &Bound<'_, PyAny>,
    row_tree: &std::collections::HashMap<String, PathNode>,
    gate: &Bound<'_, PyAny>,
    rules: RowRules,
) -> PyResult<Py<PyAny>> {
    let row = serialize_all_row(py, value, row_tree, gate, rules)?;
    if row_tree.contains_key(WHOLE_MARK)
        && !(value.is_instance_of::<PyDict>()
            || value.is_instance_of::<PyList>()
            || value.is_instance_of::<PyTuple>())
    {
        if let Ok(dict) = row.bind(py).cast::<PyDict>() {
            dict.set_item("__str__", value.str()?.to_string())?;
        }
    }
    Ok(row)
}

/// Is `value` a Django manager (a related manager included) or a QuerySet: an
/// object whose `first` / `last` is the QuerySet method (#4326)?
fn is_manager_or_queryset(value: &Bound<'_, PyAny>) -> bool {
    if is_django_queryset(value) {
        return true;
    }
    value
        .py()
        .import("django.db.models.manager")
        .and_then(|m| m.getattr("BaseManager"))
        .and_then(|cls| value.is_instance(&cls))
        .unwrap_or(false)
}

/// Is `value` a model instance, not a model class? Asked as `queryset_template_value` asks.
fn is_model_instance(value: &Bound<'_, PyAny>) -> bool {
    !value.is_instance_of::<pyo3::types::PyType>()
        && value.hasattr("_meta").unwrap_or(false)
        && value.hasattr("pk").unwrap_or(false)
}

/// `djust.serialization.model_identity`, resolved once per process (#3911).
fn row_identity(py: Python<'_>) -> PyResult<&Py<PyAny>> {
    static FN: pyo3::sync::PyOnceLock<Py<PyAny>> = pyo3::sync::PyOnceLock::new();
    FN.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
        Ok(py
            .import("djust.serialization")?
            .getattr("model_identity")?
            .unbind())
    })
}

/// `djust.serialization.value_text`, resolved once per process (#4269 review).
fn row_value_text(py: Python<'_>) -> PyResult<&Py<PyAny>> {
    static FN: pyo3::sync::PyOnceLock<Py<PyAny>> = pyo3::sync::PyOnceLock::new();
    FN.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
        Ok(py
            .import("djust.serialization")?
            .getattr("value_text")?
            .unbind())
    })
}

/// What a name the template reads INTO (`i.owner.name`, `{% for s in i.siblings %}{{ s.name }}`)
/// stands for: a method is called, as Django calls it, and anything else is itself.
///
/// `None` when the call guard refuses it (the name is left out, as a leaf's is) or the call
/// fails, which is mostly a method that needs arguments. A manager is callable too, and is
/// walked as the object it is.
fn called_method_value<'py>(value: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
    if !value.is_callable() || is_manager_or_queryset(value) {
        return Ok(Some(value.clone()));
    }
    if !djust_core::template_call_guard(value).may_call() {
        return Ok(None);
    }
    Ok(value.call0().ok())
}

/// `value` reduced to what `tree` reads of it. The Python twin is `take_by_tree`.
///
/// The template reads the ITEMS of a list, tuple, set or QuerySet, and the values of a dict.
/// An object among them is walked by the same tree through the serialization gate; plain data
/// is kept whole.
fn value_by_tree(
    py: Python,
    value: &Bound<'_, PyAny>,
    tree: &std::collections::HashMap<String, PathNode>,
    gate: &Bound<'_, PyAny>,
    rules: RowRules,
    depth: usize,
) -> PyResult<Py<PyAny>> {
    if depth >= 64 {
        return Err(pyo3::exceptions::PyRecursionError::new_err(
            "queryset property exceeds the container nesting limit",
        ));
    }
    if value.is_none() {
        return Ok(py.None());
    }
    if value.is_instance_of::<PyDict>() {
        // `{% for k, v in i.info.items %}{{ v.name }}` reads `name` off every value.
        let every = ["items", "values"].iter().find_map(|name| tree.get(*name));
        let whole = queryset_template_value(value, depth, rules.keep_types)?;
        let shipped = whole.bind(py).cast::<PyDict>()?;
        for (key, item) in value.cast::<PyDict>()?.iter() {
            let Ok(name) = key.extract::<String>() else {
                continue;
            };
            if let Some(PathNode::Object(nested)) = tree.get(&name).or(every) {
                let item = value_by_tree(py, &item, nested, gate, rules, depth + 1)?;
                shipped.set_item(name, item)?;
            }
        }
        return Ok(whole);
    }
    let items: Vec<Bound<'_, PyAny>> = if value.is_instance_of::<PyList>()
        || value.is_instance_of::<PyTuple>()
        || value.is_instance_of::<pyo3::types::PySet>()
        || value.is_instance_of::<pyo3::types::PyFrozenSet>()
    {
        value.try_iter()?.collect::<PyResult<_>>()?
    } else if is_django_queryset(value) && !tree.contains_key("all") {
        if all_is_read_through_methods(value, tree) {
            return serialize_all_methods(py, value, tree, gate, rules);
        }
        capped_rows_or_empty(value, rules.cap)?
    } else if depth > 0 && is_plain_scalar(value) {
        return queryset_template_value(value, depth, rules.keep_types);
    } else {
        return serialize_object_with_paths(py, value, tree, gate, rules);
    };
    let shipped = items
        .iter()
        .map(|item| value_by_tree(py, item, tree, gate, rules, depth + 1))
        .collect::<PyResult<Vec<_>>>()?;
    Ok(PyList::new(py, shipped)?.into_any().unbind())
}

/// Plain data among a container's items: the engine reads into it by itself.
fn is_plain_scalar(value: &Bound<'_, PyAny>) -> bool {
    value.is_instance_of::<pyo3::types::PyString>()
        || value.is_instance_of::<pyo3::types::PyInt>()
        || value.is_instance_of::<pyo3::types::PyFloat>()
        || value.is_instance_of::<pyo3::types::PyDate>()
        || value.is_instance_of::<pyo3::types::PyTime>()
        || value.is_instance_of::<pyo3::types::PyDelta>()
        || djust_core::is_decimal(value)
}

/// Serialize a single Python object based on path tree
fn serialize_object_with_paths(
    py: Python,
    obj: &Bound<'_, PyAny>,
    tree: &std::collections::HashMap<String, PathNode>,
    gate: &Bound<'_, PyAny>,
    rules: RowRules,
) -> PyResult<Py<PyAny>> {
    let result = PyDict::new(py);

    // Every attribute this function reads is gated by the ONE serialization
    // chokepoint (#2685). A denied name is omitted from the dict, so the
    // template renders `string_if_invalid` (empty) — the same outcome as the
    // eager channel.
    let permitted = gated_names(py, obj, tree, gate)?;

    // A row the template also prints whole (#3911) carries what a serialized
    // model carries for that: its identity map (`id`, `pk`, `__str__`,
    // `__model__`, `djust.serialization.model_identity`, the one producer), so
    // the renderer prints `__str__` and treats the map as a model, not a dict
    // (`{{ u.items }}` is empty, as on Django). Keys the paths already filled
    // win. A non-model row gets its text only (`value_text`); a `__str__` that raises leaves
    // the key out, as a whole row's serializer does.
    if tree.contains_key(ROW_TEXT_KEY) {
        if obj.hasattr("_meta").unwrap_or(false) {
            if let Ok(identity) = row_identity(py)?.bind(py).call1((obj,)) {
                if let Ok(identity) = identity.cast::<PyDict>() {
                    for (key, value) in identity.iter() {
                        if !result.contains(&key)? {
                            result.set_item(key, value)?;
                        }
                    }
                }
            }
        } else if let Ok(text) = row_value_text(py)?.bind(py).call1((obj,)) {
            // The text Django prints (a date localized), not `str()` (#4269 review).
            result.set_item(ROW_TEXT_KEY, text)?;
        }
    }

    for (attr_name, node) in tree {
        if !permitted.contains(attr_name) {
            continue;
        }

        // Try to access attribute
        let attr_result = obj.getattr(attr_name.as_str());

        if attr_result.is_err() {
            continue; // Attribute doesn't exist, skip
        }

        let attr_value = attr_result?;

        // Check if None
        if attr_value.is_none() {
            result.set_item(attr_name, py.None())?;
            continue;
        }

        // `team.__str__` alone: the template compares `team` and reads no field of it
        // (#4502). A related model carries its identity map; anything else is the plain
        // value it is without the comparison.
        let compared = match node {
            PathNode::Object(nested)
                if nested.len() == 1 && nested.contains_key(ROW_TEXT_KEY) && attr_name != "all" =>
            {
                Some(nested)
            }
            _ => None,
        };
        let node = match compared {
            Some(_) if !is_model_instance(&attr_value) => &PathNode::Leaf,
            _ => node,
        };
        match node {
            PathNode::Leaf => {
                // Check if it's a callable (method) - try calling it first
                if attr_value.is_callable() {
                    // Django's callable block, asked of the ONE rule the sidecar
                    // walk asks (`djust_core::template_call_guard`): an
                    // `alters_data` callable is never called and a
                    // `do_not_call_in_templates` one is never called either.
                    // Before #3772 this arm `call0()`-ed EVERYTHING it was
                    // handed, so `{{ users.delete }}` ran `Model.delete()` on
                    // every row of the queryset, `{{ u.groups.clear }}` ran the
                    // related manager's `clear`, and `{{ u.save }}` saved. The
                    // name is OMITTED, as a denied name is, so the template
                    // renders `string_if_invalid` — or, when the value is still
                    // reachable, the guarded sidecar walk answers it.
                    if !djust_core::template_call_guard(&attr_value).may_call() {
                        continue;
                    }
                    // It's a method - try calling it
                    match attr_value.call0() {
                        Ok(method_result) => {
                            if let Some(nested) =
                                compared.filter(|_| is_model_instance(&method_result))
                            {
                                result.set_item(
                                    attr_name,
                                    value_by_tree(py, &method_result, nested, gate, rules, 0)?,
                                )?;
                                continue;
                            }
                            // `u.groups.all` named whole (`|length`, `{% if %}`,
                            // `{{ g }}` in the loop) is a sequence of rows. A
                            // QuerySet is not a list/tuple, so it fell through
                            // to its `repr` string: `|length` counted the
                            // characters and an EMPTY relation was truthy
                            // (#3777).
                            // So is a method that returns a QuerySet.
                            let method_result = called_all_to_list(py, &method_result, rules.cap)?;
                            // Method call succeeded - use the result
                            result.set_item(
                                attr_name,
                                queryset_template_value(&method_result, 0, rules.keep_types)?,
                            )?;
                        }
                        Err(err) => {
                            // A call that raises something other than the
                            // codegen's two is a real failure of the relation
                            // (a database error), not "needs arguments"; it
                            // propagates for `all` (#3777).
                            if attr_name == "all" && !codegen_swallows(py, &err) {
                                return Err(err);
                            }
                            // Method call failed - skip this attribute (don't insert null)
                            // This can happen if the method requires arguments
                            continue;
                        }
                    }
                } else {
                    // Not callable - it's a direct attribute value
                    let attr_value = called_all_to_list(py, &attr_value, rules.cap)?;
                    result.set_item(
                        attr_name,
                        queryset_template_value(&attr_value, 0, rules.keep_types)?,
                    )?;
                }
            }
            PathNode::Object(nested_tree) => {
                // `u.groups.all.name`: `all` is the manager's method and its
                // children are read off each ROW it yields (#3777).
                if attr_name == "all" && attr_value.is_callable() {
                    let rows = match call_all(&attr_value)? {
                        CalledAll::Refused => continue,
                        CalledAll::Empty => Vec::new(),
                        CalledAll::Called(queryset) if all_is_read_for_length(nested_tree) => {
                            result.set_item(
                                attr_name,
                                all_length_placeholders(py, &queryset, rules.cap)?,
                            )?;
                            continue;
                        }
                        CalledAll::Called(queryset) => {
                            // `u.groups.all.count` / `.first.name` / `.exists`
                            // (#3788): the template asks the QuerySet, not its
                            // rows.
                            if all_is_read_through_methods(&queryset, nested_tree) {
                                result.set_item(
                                    attr_name,
                                    serialize_all_methods(py, &queryset, nested_tree, gate, rules)?,
                                )?;
                                continue;
                            }
                            capped_rows_or_empty(&queryset, rules.cap)?
                        }
                    };
                    let mut serialized = Vec::with_capacity(rows.len());
                    for row in &rows {
                        serialized.push(serialize_all_row(py, row, nested_tree, gate, rules)?);
                    }
                    result.set_item(attr_name, PyList::new(py, serialized)?)?;
                    continue;
                }
                // `u.groups.first.name` (#4326): the manager's (or QuerySet's)
                // `first` / `last` is a method, as after `all`; it was walked as
                // an object and shipped `{}`. Called under the one call guard,
                // and the row it returns goes through the serialization gate.
                if matches!(attr_name.as_str(), "first" | "last")
                    && attr_value.is_callable()
                    && is_manager_or_queryset(obj)
                {
                    if !djust_core::template_call_guard(&attr_value).may_call() {
                        continue;
                    }
                    let value = match attr_value.call0() {
                        Ok(value) => value,
                        Err(err) if codegen_swallows(py, &err) => continue,
                        Err(err) => return Err(err),
                    };
                    if value.is_none() {
                        result.set_item(attr_name, py.None())?;
                    } else {
                        result.set_item(
                            attr_name,
                            method_row_value(py, &value, nested_tree, gate, rules)?,
                        )?;
                    }
                    continue;
                }
                let Some(value) = called_method_value(&attr_value)? else {
                    continue;
                };
                result.set_item(
                    attr_name,
                    value_by_tree(py, &value, nested_tree, gate, rules, 0)?,
                )?;
            }
            PathNode::List(nested_tree, upto) => {
                // Iterate over list and serialize each item
                let mut list_results = Vec::new();
                let attr_value = if attr_name == "all" {
                    attr_value
                } else {
                    match called_method_value(&attr_value)? {
                        Some(value) if value.is_none() => {
                            result.set_item(attr_name, py.None())?;
                            continue;
                        }
                        Some(value) => value,
                        None => continue,
                    }
                };

                // For Django QuerySets/Managers, we need to evaluate them first
                // Try to call .all() if it exists (for QuerySets/Managers)
                //
                // `all` is a callable the template never named, so it goes
                // through the same guard as the leaf above (#3772): a model
                // whose own `all` is stamped `alters_data` (or
                // `do_not_call_in_templates`) is iterated as it is, not called.
                //
                // `u.groups.all.0.name` is the same step spelled with an index:
                // the attribute IS the `all` method, so its rows are what the
                // index reads (#3777).
                let rows_are_called_all = attr_name == "all" && attr_value.is_callable();
                let iterable = if rows_are_called_all {
                    // The index read (`all.0.name`) is the whole read of this
                    // `all`: the extractor keeps the index only then (#3862).
                    let Some(rows) = called_all_rows_upto(&attr_value, *upto, rules.cap)? else {
                        continue;
                    };
                    PyList::new(py, rows)?.into_any()
                } else if let Some(all_method) = attr_value
                    .getattr("all")
                    .ok()
                    .filter(|m| djust_core::template_call_guard(m).may_call())
                {
                    // It has .all() method - call it to get the QuerySet
                    if let Ok(queryset) = all_method.call0() {
                        // Convert QuerySet to Python list for iteration
                        if let Ok(list_func) = py.eval(c"list", None, None) {
                            if let Ok(py_list) = list_func.call1((queryset,)) {
                                py_list
                            } else {
                                attr_value.clone()
                            }
                        } else {
                            attr_value.clone()
                        }
                    } else {
                        attr_value.clone()
                    }
                } else {
                    attr_value.clone()
                };

                // Try to iterate
                if let Ok(iterator) = iterable.try_iter() {
                    for item_result in iterator {
                        let item_obj = match item_result {
                            Ok(obj) => obj,
                            Err(_) => continue,
                        };
                        let item_result = if rows_are_called_all {
                            serialize_all_row(py, &item_obj, nested_tree, gate, rules)?
                        } else {
                            serialize_object_with_paths(py, &item_obj, nested_tree, gate, rules)?
                        };
                        list_results.push(item_result);
                    }
                }

                result.set_item(attr_name, PyList::new(py, list_results)?)?;
            }
        }
    }

    Ok(result.into_any().unbind())
}

/// Preserve native temporal values for Django filters; normalize other leaves
/// using the existing queryset scalar conversion contract.
fn queryset_template_value(
    value: &Bound<'_, PyAny>,
    depth: usize,
    keep_types: bool,
) -> PyResult<Py<PyAny>> {
    let py = value.py();
    // Properties can return cyclic containers. Refuse before exhausting the
    // native stack, matching Python's recursion-error failure mode.
    if depth >= 64 {
        return Err(pyo3::exceptions::PyRecursionError::new_err(
            "queryset property exceeds the container nesting limit",
        ));
    }
    if let Ok(dict) = value.cast::<PyDict>() {
        let pairs =
            djust_core::multi_value_dict_pairs(value).unwrap_or_else(|| dict.iter().collect());
        let result = PyDict::new(py);
        for (key, item) in pairs {
            result.set_item(
                key.extract::<String>()?,
                queryset_template_value(&item, depth + 1, keep_types)?,
            )?;
        }
        return Ok(result.into_any().unbind());
    }
    let items: Option<Vec<Bound<'_, PyAny>>> = if let Ok(list) = value.cast::<PyList>() {
        Some(list.iter().collect())
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        Some(tuple.iter().collect())
    } else {
        None
    };
    if let Some(items) = items {
        let values = items
            .iter()
            .map(|item| queryset_template_value(item, depth + 1, keep_types))
            .collect::<PyResult<Vec<_>>>()?;
        return Ok(PyList::new(py, values)?.into_any().unbind());
    }
    // datetime is a date subclass; these checks also preserve user subclasses.
    if value.is_instance_of::<pyo3::types::PyDate>()
        || value.is_instance_of::<pyo3::types::PyTime>()
        || value.is_instance_of::<pyo3::types::PyDelta>()
    {
        return Ok(value.clone().unbind());
    }
    // Also as they are for a template: a safe string (its JSON form is a plain
    // one, which is then escaped) and an integer wider than 64 bits (its JSON
    // form is a float).
    if keep_types
        && (djust_core::is_decimal(value)
            || (value.is_instance_of::<pyo3::types::PyString>() && value.hasattr("__html__")?)
            || (value.is_instance_of::<pyo3::types::PyInt>() && value.extract::<i64>().is_err()))
    {
        return Ok(value.clone().unbind());
    }
    json_value_to_py(py, &queryset_value_to_json(value)?)
}

fn queryset_value_to_json(value: &Bound<'_, PyAny>) -> PyResult<serde_json::Value> {
    // Handle None
    if value.is_none() {
        return Ok(serde_json::Value::Null);
    }

    // Try bool first (before int, since bool is subclass of int in Python)
    if let Ok(b) = value.extract::<bool>() {
        return Ok(serde_json::Value::Bool(b));
    }

    // Try int
    if let Ok(i) = value.extract::<i64>() {
        return Ok(serde_json::Value::Number(i.into()));
    }

    // Decimal before float (#2214): exact digits as a JSON string.
    if djust_core::is_decimal(value) {
        return Ok(serde_json::Value::String(value.str()?.extract::<String>()?));
    }

    // Try float
    if let Ok(f) = value.extract::<f64>() {
        if let Some(num) = serde_json::Number::from_f64(f) {
            return Ok(serde_json::Value::Number(num));
        }
    }

    // Try string (covers str, datetime, UUID, etc via __str__)
    if let Ok(s) = value.extract::<String>() {
        return Ok(serde_json::Value::String(s));
    }

    // Fallback: convert to string
    match value.str() {
        Ok(s) => Ok(serde_json::Value::String(s.to_string())),
        Err(_) => Ok(serde_json::Value::Null),
    }
}

/// The text a text node at `path` holds for the raw HTML `raw` (#2898):
/// decoded, except inside the elements html5ever keeps as RAW text — `script`,
/// `style`, `xmp`, `iframe`, `noembed`, `noframes`, `plaintext`, and
/// `noscript` (the parser runs with scripting enabled) — whose body is kept
/// verbatim. Under an `svg`/`math` ancestor those same tag names are foreign
/// elements whose text IS decoded (and `foreignObject` switches back), so the
/// fast path does not guess there: `None`, full parse. `None` too when the
/// text can't be decoded exactly (see [`decode_text_entities`]), and inside a
/// `dj-update="ignore"` element, whose content the page owns: the full diff
/// keeps the old one there.
fn text_node_value(vdom: &VNode, path: &[usize], raw: &str) -> Option<String> {
    let (_, parent_path) = path.split_last()?;
    let parent = get_vdom_node(vdom, parent_path)?;
    let ignored = |node: &VNode| node.attrs.get("dj-update").is_some_and(|v| v == "ignore");
    if (0..=parent_path.len()).any(|n| get_vdom_node(vdom, &parent_path[..n]).is_some_and(ignored))
    {
        return None;
    }
    // The one raw-text list, shared with the VDOM serializer (#3045).
    let raw_parent = djust_core::raw_text::is_raw_text_element(&parent.tag);
    if raw_parent {
        let foreign = (0..=parent_path.len()).any(|n| {
            get_vdom_node(vdom, &parent_path[..n]).is_some_and(|a| {
                a.tag.eq_ignore_ascii_case("svg") || a.tag.eq_ignore_ascii_case("math")
            })
        });
        return if foreign { None } else { Some(raw.to_string()) };
    }
    decode_text_entities(raw).map(std::borrow::Cow::into_owned)
}

/// Whether swapping a text node's raw HTML `old_raw` for `new_raw` could
/// parse to something other than `new_raw` decoded: the parser drops a newline
/// that opens the first text of `<pre>`, `<listing>` and `<textarea>`, turns
/// CR and CRLF into LF, and drops a NUL in body text (U+FFFD in RCDATA and
/// raw text). The parse-skipping paths cannot see the parent, so they refuse
/// a change in the leading newline, any CR and any NUL (#4325).
fn text_change_needs_parse(old_raw: &str, new_raw: &str) -> bool {
    old_raw.starts_with('\n') != new_raw.starts_with('\n')
        || new_raw.bytes().any(|b| b == b'\r' || b == b'\0')
}

/// Decode the character references a text node's raw HTML may carry, the way
/// the HTML parser would, for the parse-skipping fast paths (#2898).
///
/// Handles what Django's escaping (and `escape`/`force_escape`) emits —
/// `&amp;` `&lt;` `&gt;` `&quot;` `&#x27;` `&#39;` — plus `&apos;` and
/// `;`-terminated decimal / hex references to ordinary characters. Anything
/// else containing `&` (other named entities such as `&nbsp;`, references
/// without `;`, NUL / C1 / surrogate code points the parser remaps) returns
/// `None`, and the caller falls back to the full parse, which is always right.
/// Text with no `&` is returned borrowed.
fn decode_text_entities(raw: &str) -> Option<std::borrow::Cow<'_, str>> {
    if !raw.contains('&') {
        return Some(std::borrow::Cow::Borrowed(raw));
    }
    let mut out = String::with_capacity(raw.len());
    let mut rest = raw;
    while let Some(amp) = rest.find('&') {
        out.push_str(&rest[..amp]);
        let tail = &rest[amp + 1..];
        let semi = tail.find(';')?;
        // The longest reference we accept is `#x10FFFF` (8 bytes).
        if semi == 0 || semi > 8 {
            return None;
        }
        let name = &tail[..semi];
        let ch = match name {
            "amp" => '&',
            "lt" => '<',
            "gt" => '>',
            "quot" => '"',
            "apos" => '\'',
            _ => {
                let digits = name.strip_prefix('#')?;
                let code = if let Some(hex) = digits
                    .strip_prefix('x')
                    .or_else(|| digits.strip_prefix('X'))
                {
                    if hex.is_empty() || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
                        return None;
                    }
                    u32::from_str_radix(hex, 16).ok()?
                } else {
                    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
                        return None;
                    }
                    digits.parse::<u32>().ok()?
                };
                // The parser remaps NUL, C0 controls it rejects and the C1
                // range (windows-1252 table); leave those to it.
                if code < 0x20 && !matches!(code, 0x09 | 0x0A | 0x0C) {
                    return None;
                }
                if (0x7F..=0x9F).contains(&code) {
                    return None;
                }
                char::from_u32(code)?
            }
        };
        out.push(ch);
        rest = &tail[semi + 1..];
    }
    out.push_str(rest);
    Some(std::borrow::Cow::Owned(out))
}

/// Build a map from template node index to VDOM text node path.
/// For each fragment that's plain text (no HTML tags), find the matching
/// text node in the VDOM by walking it depth-first and matching content.
/// Attempt a text-region fast path: compute common prefix/suffix on the
/// full pre-hydration HTML and, if the divergence is a single text span,
/// patch the corresponding VDOM text node in place. Skips html5ever.
///
/// Returns `Some(plan)` if the fast path can be taken: the text edits to
/// apply to `old_vdom` (with [`apply_text_region_edits`]) and the patches.
/// Returns `None` if the diff crosses a tag boundary, spans multiple
/// text nodes, contains HTML entities that would confuse the offset
/// math, or any validation fails — in which case the caller falls back
/// to the full html5ever path. The tree is only borrowed, so a decline
/// cannot have touched it (#4325 C1); the index is updated only on success.
fn try_text_region_fast_path(
    old_html: &str,
    new_html: &str,
    old_vdom: &VNode,
    text_node_index: &mut [TextNodeEntry],
) -> Option<TextRegionPlan> {
    // Without an index we can't resolve pfx → VDOM path cheaply. The
    // caller should have built one after the previous full-parse render.
    if text_node_index.is_empty() {
        return None;
    }
    let old_bytes = old_html.as_bytes();
    let new_bytes = new_html.as_bytes();
    let old_len = old_bytes.len();
    let new_len = new_bytes.len();
    let min_len = old_len.min(new_len);

    // Common prefix (bytewise)
    let mut pfx = 0;
    while pfx < min_len && old_bytes[pfx] == new_bytes[pfx] {
        pfx += 1;
    }

    // Common suffix (cannot overlap the prefix)
    let mut sfx = 0;
    let max_sfx = min_len - pfx;
    while sfx < max_sfx && old_bytes[old_len - 1 - sfx] == new_bytes[new_len - 1 - sfx] {
        sfx += 1;
    }

    // Snap pfx and sfx back to UTF-8 char boundaries. Common prefix can
    // stop mid-multibyte-char when the diverging char shares leading
    // bytes (e.g. '↑' vs '↓': both start 0xE2 0x86). Slicing &str on
    // a non-boundary byte index would panic.
    while pfx > 0 && !old_html.is_char_boundary(pfx) {
        pfx -= 1;
    }
    while pfx > 0 && !new_html.is_char_boundary(pfx) {
        pfx -= 1;
    }
    // Re-snap sfx for both strings so old_len - sfx and new_len - sfx
    // are both char boundaries.
    while sfx > 0
        && (!old_html.is_char_boundary(old_len - sfx) || !new_html.is_char_boundary(new_len - sfx))
    {
        sfx -= 1;
    }

    // If nothing differs (shouldn't happen when changed_keys is set, but
    // be defensive), there's no patch to produce.
    if pfx == old_len && pfx == new_len {
        return Some(TextRegionPlan::default());
    }

    // Defensive: ensure slicing ranges are valid after snapping.
    if pfx > old_len - sfx || pfx > new_len - sfx {
        return None;
    }

    let old_mid = &old_html[pfx..old_len - sfx];
    let new_mid = &new_html[pfx..new_len - sfx];

    // Safety: middle must be tag-free on BOTH sides. Tag chars here mean
    // the structure actually changed, not just a text value.
    if old_mid.as_bytes().iter().any(|&b| b == b'<' || b == b'>')
        || new_mid.as_bytes().iter().any(|&b| b == b'<' || b == b'>')
    {
        return None;
    }

    // After-region boundary: the char right after the diff must be
    // inside the same text node (not open-tag), otherwise multiple text
    // nodes are affected. If the byte at `after_idx` is '<', we're
    // cleanly at the text/tag boundary — valid. If it's something else
    // (e.g. more text), that's also fine (diff is in the middle).
    // If it's '>' we've likely misaligned; bail.
    let after_idx = old_len - sfx;
    if after_idx < old_len && old_bytes[after_idx] == b'>' {
        return None;
    }

    // Binary-search the pre-built text-node index for the entry whose
    // HTML byte range contains `pfx`. The index is sorted by
    // `html_start`, so we find the last entry with `html_start <= pfx`
    // and confirm it covers the position.
    let entry_idx = {
        use std::cmp::Ordering;
        match text_node_index.binary_search_by(|e| {
            if pfx < e.html_start {
                Ordering::Greater
            } else if pfx >= e.html_end {
                Ordering::Less
            } else {
                Ordering::Equal
            }
        }) {
            Ok(i) => i,
            Err(_) => return None, // pfx falls inside a tag, outside any text node
        }
    };
    let entry = &text_node_index[entry_idx];

    // Compute where in the text node (byte offset within its HTML text)
    // the diff starts.
    let offset_in_text = pfx - entry.html_start;

    // Diff span must fit entirely within this text node in HTML terms.
    if pfx + old_mid.len() > entry.html_end {
        return None;
    }

    let path = entry.path();
    let (old_text, djust_id) = text_node_at(old_vdom, &path)?;
    let (old_text, djust_id) = (old_text.to_string(), djust_id.to_string());
    let old_html_end = entry.html_end;

    // The index's byte range is the node's RAW html; the VDOM holds the
    // DECODED text. Splice in the raw domain, then decode (#2898): splicing
    // the raw `new_mid` into decoded text turned `a &amp; b` into a SetText
    // of the literal entity. The old raw text must decode to exactly what the
    // VDOM holds, or the index is not describing this node — bail.
    if old_html_end > old_len
        || !old_html.is_char_boundary(entry.html_start)
        || !old_html.is_char_boundary(old_html_end)
    {
        return None;
    }
    let old_raw = &old_html[entry.html_start..old_html_end];
    if text_node_value(old_vdom, &path, old_raw).as_deref() != Some(old_text.as_str()) {
        return None;
    }
    let end_in_raw = offset_in_text + old_mid.len();
    if end_in_raw > old_raw.len()
        || !old_raw.is_char_boundary(offset_in_text)
        || !old_raw.is_char_boundary(end_in_raw)
    {
        return None;
    }
    let mut new_raw =
        String::with_capacity(old_raw.len() + new_mid.len().saturating_sub(old_mid.len()));
    new_raw.push_str(&old_raw[..offset_in_text]);
    new_raw.push_str(new_mid);
    new_raw.push_str(&old_raw[end_in_raw..]);
    if text_change_needs_parse(old_raw, &new_raw) {
        return None;
    }
    let new_text = text_node_value(old_vdom, &path, &new_raw)?;

    // #2999: whether a whitespace-only text node survives the parse depends on
    // its neighbours (kept as `" "` between inline siblings, dropped
    // otherwise). The fast path cannot see neighbours, so leave that to the
    // full parse.
    if is_html_whitespace_only(&new_text) {
        return None;
    }

    // Never patch a node the current VDOM doesn't hold as text (#2999).
    if !get_vdom_node(old_vdom, &path).is_some_and(|n| n.is_text()) {
        return None;
    }

    // Keep the index in sync for subsequent fast-path renders: the
    // changed entry grows/shrinks by (new_mid - old_mid) bytes, and
    // every downstream entry's HTML range shifts by the same amount.
    let new_html_end = old_html_end + new_mid.len() - old_mid.len();
    text_node_index[entry_idx].html_end = new_html_end;
    if new_mid.len() != old_mid.len() {
        let delta_add = new_mid.len() as isize - old_mid.len() as isize;
        for e in &mut text_node_index[entry_idx + 1..] {
            e.html_start = (e.html_start as isize + delta_add) as usize;
            e.html_end = (e.html_end as isize + delta_add) as usize;
        }
    }

    let d = if djust_id.is_empty() {
        None
    } else {
        Some(djust_id)
    };
    // The parent's dj-id is read from the old tree: a text edit never
    // changes an element's id, so it is the id the patched tree holds.
    let patch = djust_vdom::set_text_patch(old_vdom, path.clone(), d, new_text.clone());
    Some(TextRegionPlan {
        edits: vec![TextRegionEdit {
            path,
            text: new_text,
        }],
        patches: vec![patch],
    })
}

/// One text node a text-region fast path rewrites (#4325 C1).
#[derive(Debug)]
struct TextRegionEdit {
    path: Vec<usize>,
    text: String,
}

/// What a text-region fast path decided, before anything is mutated
/// (#4325 C1): the edits to apply to the old tree and the patches that
/// describe them. No edits and no patches is the no-diff outcome.
#[derive(Debug, Default)]
struct TextRegionPlan {
    edits: Vec<TextRegionEdit>,
    patches: Vec<djust_vdom::Patch>,
}

/// Apply a [`TextRegionPlan`]'s edits to `vdom` in place (#4325 C1). Every
/// path is checked to name a text node first, so `false` means nothing was
/// written and the caller falls back to the full parse; the fast paths
/// validated the paths already, so it is not expected. Never panics (it runs
/// under the FFI boundary). Same writes as the clone-and-patch they replace: the text, and
/// the node's cached HTML cleared.
fn apply_text_region_edits(vdom: &mut VNode, edits: &[TextRegionEdit]) -> bool {
    if !edits
        .iter()
        .all(|e| get_vdom_node(vdom, &e.path).is_some_and(|n| n.is_text()))
    {
        return false;
    }
    for edit in edits {
        if let Some(node) = get_vdom_node_mut(vdom, &edit.path) {
            node.text = Some(edit.text.clone().into());
            node.cached_html = None;
        }
    }
    true
}

/// Most text nodes [`try_multi_text_region_fast_path`] patches in one render
/// (#4325). Past this the full parse + diff is the better bet anyway.
const MAX_TEXT_REGIONS: usize = 8;

/// The text-region fast path for a diff that touches SEVERAL text nodes
/// (#4325), e.g. two cells of one row re-rendered by a list item delta.
/// Called only when [`try_text_region_fast_path`] declined.
///
/// Walks the `text_node_index` from the text node holding the first
/// differing byte. The index covers every non-blank text run inside the
/// root, so between two consecutive entries there is only markup (and blank
/// runs). Each step requires that markup to be byte-identical in the new
/// HTML at the shifted offset, and takes the node's new text run as the
/// bytes up to the next `<`. The walk stops once the rest of the old HTML is
/// inside the common suffix at the final shift. So the new document is the
/// old one with only text runs replaced by tag-free text, and the parse of it
/// differs from the old tree only in those text nodes. Each changed node is
/// then validated as the single-span path does (the old raw run decodes to
/// the VDOM's text, the node is a text node, the new text is not blank),
/// plus refusing `>`, CR, NUL and a change in a leading newline (which the
/// parser drops after `<pre>`/`<textarea>`). Any doubt: `None`, full parse.
/// The index is updated only when the path is taken, and the tree is only
/// borrowed: the caller applies the returned plan (#4325 C1).
fn try_multi_text_region_fast_path(
    old_html: &str,
    new_html: &str,
    old_vdom: &VNode,
    text_node_index: &mut [TextNodeEntry],
) -> Option<TextRegionPlan> {
    if text_node_index.is_empty() {
        return None;
    }
    let old_bytes = old_html.as_bytes();
    let new_bytes = new_html.as_bytes();
    let old_len = old_bytes.len();
    let new_len = new_bytes.len();
    let min_len = old_len.min(new_len);
    let mut pfx = 0;
    while pfx < min_len && old_bytes[pfx] == new_bytes[pfx] {
        pfx += 1;
    }
    if pfx == old_len && pfx == new_len {
        return None;
    }
    let mut sfx = 0;
    let max_sfx = min_len - pfx;
    while sfx < max_sfx && old_bytes[old_len - 1 - sfx] == new_bytes[new_len - 1 - sfx] {
        sfx += 1;
    }
    let tail_start = old_len - sfx;
    let final_shift = new_len as isize - old_len as isize;

    // The entry whose run holds (or ends right at) the first differing byte.
    let mut i = text_node_index.partition_point(|e| e.html_start <= pfx);
    if i == 0 {
        return None;
    }
    i -= 1;
    if pfx > text_node_index[i].html_end {
        return None;
    }
    let first = i;

    // (index entry, new run length, new decoded text)
    let mut changes: Vec<(usize, usize, String)> = Vec::new();
    let mut shift: isize = 0;
    loop {
        let entry = &text_node_index[i];
        if old_bytes.get(entry.html_end) != Some(&b'<') {
            return None;
        }
        let new_start = usize::try_from(entry.html_start as isize + shift).ok()?;
        let new_end = new_start
            + new_bytes
                .get(new_start..)?
                .iter()
                .position(|&b| b == b'<')?;
        let old_raw = old_html.get(entry.html_start..entry.html_end)?;
        let new_raw = new_html.get(new_start..new_end)?;
        if old_raw != new_raw {
            if changes.len() == MAX_TEXT_REGIONS {
                return None;
            }
            if new_raw.bytes().any(|b| b == b'>') || text_change_needs_parse(old_raw, new_raw) {
                return None;
            }
            let entry_path = entry.path();
            let (old_text, _) = text_node_at(old_vdom, &entry_path)?;
            if text_node_value(old_vdom, &entry_path, old_raw).as_deref() != Some(old_text) {
                return None;
            }
            let new_text = text_node_value(old_vdom, &entry_path, new_raw)?;
            if is_html_whitespace_only(&new_text) {
                return None;
            }
            changes.push((i, new_raw.len(), new_text));
            shift += new_raw.len() as isize - old_raw.len() as isize;
        }
        // Everything after this run is common suffix at the final shift.
        if entry.html_end >= tail_start && shift == final_shift {
            break;
        }
        let Some(next) = text_node_index.get(i + 1) else {
            if old_bytes.get(entry.html_end..)? != new_bytes.get(new_end..)? {
                return None;
            }
            break;
        };
        let next_new_start = usize::try_from(next.html_start as isize + shift).ok()?;
        if next.html_start < entry.html_end
            || next_new_start < new_end
            || old_bytes.get(entry.html_end..next.html_start)?
                != new_bytes.get(new_end..next_new_start)?
        {
            return None;
        }
        i += 1;
    }
    if changes.is_empty() {
        return None;
    }

    let mut patches = Vec::with_capacity(changes.len());
    let mut edits = Vec::with_capacity(changes.len());
    for (idx, _, new_text) in &changes {
        let path = text_node_index[*idx].path();
        let (_, own_id) = text_node_at(old_vdom, &path)?;
        let d = if own_id.is_empty() {
            None
        } else {
            Some(own_id.to_string())
        };
        // The parent's dj-id plus this node's index in it (#4001), as the
        // tree diff emits them; only together, and only when the parent has one.
        let (parent_d, index) = match path.split_last() {
            Some((&index, parent_path)) => get_vdom_node(old_vdom, parent_path)
                .and_then(|parent| parent.djust_id.clone())
                .filter(|id| !id.is_empty())
                .map_or((None, None), |id| (Some(id), Some(index))),
            None => (None, None),
        };
        patches.push(djust_vdom::Patch::SetText {
            path: path.clone(),
            d,
            text: new_text.clone(),
            parent_d: Option::map(parent_d, String::from),
            index,
        });
        edits.push(TextRegionEdit {
            path,
            text: new_text.clone(),
        });
    }

    // Shift the index: each changed run takes its new length, and every
    // later entry moves by the cumulative difference.
    let mut delta: isize = 0;
    let mut pending = changes.into_iter().peekable();
    for (j, entry) in text_node_index.iter_mut().enumerate().skip(first) {
        let start = (entry.html_start as isize + delta) as usize;
        if let Some((_, new_run_len, _)) = pending.next_if(|c| c.0 == j) {
            let old_run_len = entry.html_end - entry.html_start;
            entry.html_start = start;
            entry.html_end = start + new_run_len;
            delta += new_run_len as isize - old_run_len as isize;
        } else {
            entry.html_end =
                (entry.html_end as isize + (start as isize - entry.html_start as isize)) as usize;
            entry.html_start = start;
        }
    }
    Some(TextRegionPlan { edits, patches })
}

fn starts_with_ci(slice: &[u8], prefix: &[u8]) -> bool {
    slice.len() >= prefix.len()
        && slice
            .iter()
            .zip(prefix.iter())
            .all(|(a, b)| a.eq_ignore_ascii_case(b))
}

/// Case-insensitive `needle` search in `hay` starting at `from`.
fn find_ci(hay: &[u8], from: usize, needle: &[u8]) -> Option<usize> {
    if from > hay.len() {
        return None;
    }
    hay[from..]
        .windows(needle.len())
        .position(|w| w.eq_ignore_ascii_case(needle))
        .map(|p| from + p)
}

/// If `bytes[i]` (a `<`) opens an HTML comment, a script/style raw-text
/// element, or a textarea RCDATA element (entities decode, but tags are text),
/// return the byte offset just past the END of that region.
/// Anything tag-shaped inside such a region is text, not markup: a
/// JavaScript comment reading `<div dj-root>` must neither be selected as
/// the root nor move the depth counter (#2663). Returns `None` when
/// `bytes[i]` starts an ordinary tag. An unterminated region runs to EOF.
///
/// By tag name only: inside `<svg>` / `<math>` a `<style>` / `<script>` body
/// is markup to the parser, and this still skips it. Left as is because the
/// Python twin (`_mask_for_root_search`) applies the same rule and the two
/// must agree (#1646); the text index this range feeds refuses foreign
/// style/script itself (`scan_html_text_runs`). Making the root search
/// namespace-aware means changing both twins together.
fn skip_raw_text_region(bytes: &[u8], i: usize) -> Option<usize> {
    if bytes[i..].starts_with(b"<!--") {
        if bytes[i + 4..].starts_with(b">") {
            return Some(i + 5);
        }
        if bytes[i + 4..].starts_with(b"->") {
            return Some(i + 6);
        }
        let mut cursor = i + 4;
        while cursor < bytes.len() {
            if bytes[cursor..].starts_with(b"-->") {
                return Some(cursor + 3);
            }
            if bytes[cursor..].starts_with(b"--!>") {
                return Some(cursor + 4);
            }
            cursor += 1;
        }
        return Some(bytes.len());
    }
    if matches!(bytes.get(i + 1), Some(b'!' | b'?'))
        || (bytes.get(i + 1) == Some(&b'/')
            && bytes
                .get(i + 2)
                .is_some_and(|c| !c.is_ascii_alphabetic() && *c != b'>'))
    {
        return Some(
            bytes[i..]
                .iter()
                .position(|&c| c == b'>')
                .map_or(bytes.len(), |end| i + end + 1),
        );
    }
    for name in [&b"script"[..], &b"style"[..], &b"textarea"[..]] {
        let after = i + 1 + name.len();
        if after < bytes.len()
            && starts_with_ci(&bytes[i + 1..], name)
            && (html_space(bytes[after]) || matches!(bytes[after], b'/' | b'>'))
        {
            let Ok(open_end) = find_open_tag_end(bytes, i) else {
                return Some(bytes.len());
            };
            let open_end = open_end + 1;
            let Some(close_start) = find_text_region_close(bytes, open_end, name) else {
                return Some(bytes.len());
            };
            let Ok(close_end) = find_open_tag_end(bytes, close_start) else {
                return Some(bytes.len());
            };
            return Some(close_end + 1);
        }
    }
    None
}

/// RCDATA/raw-text ends at the first matching end-tag token, not a nested tag.
fn find_text_region_close(bytes: &[u8], from: usize, name: &[u8]) -> Option<usize> {
    let mut close = b"</".to_vec();
    close.extend_from_slice(name);
    let mut search = from;
    while let Some(candidate) = find_ci(bytes, search, &close) {
        if bytes
            .get(candidate + close.len())
            .is_some_and(|&c| html_space(c) || matches!(c, b'/' | b'>'))
        {
            return Some(candidate);
        }
        search = candidate + close.len();
    }
    None
}

/// Which root-relevant ATTRIBUTE NAMES an open tag's body (the bytes between
/// `<` and `>`) carries: preceded by ASCII whitespace, followed by whitespace,
/// `=`, `/` or the end of the tag, and NOT inside a quoted attribute value
/// (`value="x dj-root y"` is text). A bare prefix match also accepted
/// `dj-view-transitions` (a `<body>` attribute) and `dj-viewport-top`, and
/// missed a tab or newline before the name. This is the twin of the Python
/// `mixins/template.py::_DJ_ROOT_RE` / `_DJ_VIEW_RE` (#2892, #2981, #1646).
#[derive(Default, Clone, Copy)]
struct RootAttrs {
    root: bool,
    view: bool,
    embedded: bool,
    lazy: bool,
}

impl RootAttrs {
    /// A container of ANOTHER view: an embedded `{% live_render %}` child's
    /// wrapper (`dj-view` + `data-djust-embedded`, sticky or not) or a lazy
    /// view's container (`dj-view` + `dj-lazy`). Its subtree belongs to that
    /// view, so it is never claimed as the parent's root (#3031, #3302).
    fn is_embedded_wrapper(self) -> bool {
        self.view && (self.embedded || self.lazy)
    }

    /// The attributes of both tags (presence only).
    fn merge(self, other: Self) -> Self {
        Self {
            root: self.root || other.root,
            view: self.view || other.view,
            embedded: self.embedded || other.embedded,
            lazy: self.lazy || other.lazy,
        }
    }
}

fn root_attrs(tag_body: &[u8]) -> RootAttrs {
    let mut found = RootAttrs::default();
    if let Some((_, attrs)) = scan_tag_body(tag_body, 0) {
        for &(start, end, _) in &attrs {
            let name = &tag_body[start..end];
            found.root |= name.eq_ignore_ascii_case(b"dj-root");
            found.view |= name.eq_ignore_ascii_case(b"dj-view");
            found.embedded |= name.eq_ignore_ascii_case(b"data-djust-embedded");
            found.lazy |= name.eq_ignore_ascii_case(b"dj-lazy");
        }
    }
    found
}

/// One attribute of a tag body: `(name start, name end, attribute end)`.
type AttrSpan = (usize, usize, usize);

/// HTML attribute states shared by the opening and balancing walks (#3054).
/// A quote is special only at the start of a value after '='. In unquoted
/// values and names both quotes and '<' are literal parse errors.
/// Returns the '>' offset (or EOF) and, per attribute, `(name start, name
/// end, attribute end)`: the attribute ends after its value, or with its name
/// when it has none.
fn scan_tag_body(bytes: &[u8], start: usize) -> Option<(usize, Vec<AttrSpan>)> {
    let mut i = start;
    if bytes.get(i) == Some(&b'/') {
        i += 1;
    }
    while i < bytes.len() && !html_space(bytes[i]) && !matches!(bytes[i], b'/' | b'>') {
        i += 1;
    }
    let mut attrs = Vec::new();
    while i < bytes.len() {
        while i < bytes.len() && (html_space(bytes[i]) || bytes[i] == b'/') {
            i += 1;
        }
        if i == bytes.len() || bytes[i] == b'>' {
            break;
        }
        let begin = i;
        i += 1; // an initial '=' is part of an invalid attribute NAME
        while i < bytes.len() && !html_space(bytes[i]) && !matches!(bytes[i], b'/' | b'>' | b'=') {
            i += 1;
        }
        let name_end = i;
        let mut attr_end = i;
        while i < bytes.len() && html_space(bytes[i]) {
            i += 1;
        }
        if bytes.get(i) == Some(&b'=') {
            i += 1;
            while i < bytes.len() && html_space(bytes[i]) {
                i += 1;
            }
            if let Some(&q @ (b'"' | b'\'')) = bytes.get(i) {
                i += 1;
                i += bytes[i..].iter().position(|&c| c == q)?;
                i += 1;
            } else {
                while i < bytes.len() && !html_space(bytes[i]) && bytes[i] != b'>' {
                    i += 1;
                }
            }
            attr_end = i;
        }
        attrs.push((begin, name_end, attr_end));
    }
    Some((i, attrs))
}

fn html_space(c: u8) -> bool {
    matches!(c, b' ' | b'\t' | b'\n' | b'\r' | b'\x0c')
}

/// Index of the terminating '>', or EOF for an unfinished token.
fn find_open_tag_end(bytes: &[u8], i: usize) -> Result<usize, usize> {
    match scan_tag_body(bytes, i + 1) {
        Some((end, _)) if end < bytes.len() => Ok(end),
        _ => Err(bytes.len()),
    }
}

/// The LiveView root element's open tag: `start` is its `<`, `end` is just
/// past its `>`, `name` its lowercased element name.
#[derive(Debug, Clone, PartialEq, Eq)]
struct RootOpen {
    start: usize,
    end: usize,
    name: Vec<u8>,
}

/// Byte offsets of the root element: its open tag, and its close tag (`<` to
/// just past `>`) when a complete one balances it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct RootSpan {
    open_start: usize,
    open_end: usize,
    close: Option<(usize, usize)>,
}

/// The LiveView root element of RENDERED html, the one locator for it: the
/// WebSocket frame (`root_content_range`), the initial-GET shell splice, the
/// streaming split and the `dj-view` stamp (`root_element_span`,
/// `dj_root_stamp_offsets`) and the text fast path all read it from here.
///
/// WHICH element is the root is the rule of the VDOM parser
/// (`djust_vdom::parser::find_liveview_root`), and where the two could read
/// the bytes differently the tokenizer html5ever runs decides (#3031): an
/// element inside another view's container is never the root, and the first
/// `dj-root` wins over the first `dj-view`. See [`find_root_open`].
/// `with_view: false` looks for `dj-root` only (the streaming split).
///
/// The close is the end tag balancing the root's own element name, with
/// `<script>` / `<style>` bodies, `<textarea>` RCDATA and HTML comments read
/// as text (#2663) and `{% ... %}` read as text too: rendered output has no
/// template branches. A `<body>` root closes at the LAST `</body>`, as
/// html5ever never closes `<body>` early (see [`find_body_close`]). With no
/// complete close tag `close` is `None`.
fn find_root_span(bytes: &[u8], with_view: bool) -> Option<RootSpan> {
    let open = find_root_open(bytes, with_view)?;
    let close = if open.name == b"body" {
        find_body_close(bytes, open.end)
    } else {
        find_root_close(bytes, open.end, &open.name)
    };
    let close = close.and_then(|start| {
        find_open_tag_end(bytes, start)
            .ok()
            .map(|end| (start, end + 1))
    });
    Some(RootSpan {
        open_start: open.start,
        open_end: open.end,
        close,
    })
}

/// The root's content: from just past its open tag to the `<` of its close
/// tag, or `None` with no root or no complete close tag.
///
/// Used to align the scanner's starting point with `find_root` in the
/// VDOM parser, which begins the VDOM tree at that same element. Without
/// this alignment, text nodes inside `<head>` (titles, meta, etc.) from
/// a base template would be counted by the scanner but not appear in
/// the VDOM, breaking the 1:1 text-node mapping.
fn find_dj_root_content_range(html: &str) -> Option<(usize, usize)> {
    let span = find_root_span(html.as_bytes(), true)?;
    span.close.map(|(close, _)| (span.open_end, close))
}

/// Rewrite ascending byte offsets into `html` as CHARACTER offsets (Python
/// string indices).
fn to_char_offsets(html: &str, offsets: &mut [usize]) {
    if html.is_ascii() {
        return;
    }
    let bytes = html.as_bytes();
    let (mut byte, mut chars) = (0, 0);
    for offset in offsets.iter_mut() {
        chars += bytes[byte..*offset]
            .iter()
            .filter(|&&b| b & 0xC0 != 0x80)
            .count();
        byte = *offset;
        *offset = chars;
    }
}

/// `(start, end)` CHARACTER offsets (Python string indices) of the content of
/// the LiveView root in rendered `html`, or `None` when there is no root or
/// its close tag is missing (the caller then keeps the whole string). See
/// [`find_root_span`].
///
/// `_extract_liveview_content` runs this on every mount and full render. The
/// Python locator it replaced masked the whole page first; on a 300-row page
/// that was about half of a mount's CPU, all of it on the process's one sync
/// thread.
#[pyfunction]
fn root_content_range(py: Python<'_>, html: &str) -> PyResult<Option<(usize, usize)>> {
    guard_panic("root_content_range", move || {
        Ok(py.detach(|| {
            let (start, end) = find_dj_root_content_range(html)?;
            let mut offsets = [start, end];
            to_char_offsets(html, &mut offsets);
            Some((offsets[0], offsets[1]))
        }))
    })
}

/// `(open_start, open_end, close_start, close_end)`, the close offsets
/// `None` without a complete close tag.
type ElementSpan = (usize, usize, Option<usize>, Option<usize>);

/// `(open_start, open_end, close_start, close_end)` CHARACTER offsets of the
/// LiveView root element in rendered `html`: its open tag `[open_start,
/// open_end)` and its close tag `[close_start, close_end)`, the last two
/// `None` when no complete close tag balances it. `None` when there is no
/// root. `with_view=False` looks for `dj-root` only. See [`find_root_span`].
#[pyfunction]
#[pyo3(signature = (html, with_view = true))]
fn root_element_span(py: Python<'_>, html: &str, with_view: bool) -> PyResult<Option<ElementSpan>> {
    guard_panic("root_element_span", move || {
        Ok(py.detach(|| {
            let span = find_root_span(html.as_bytes(), with_view)?;
            let mut offsets = vec![span.open_start, span.open_end];
            offsets.extend(span.close.map(|(s, e)| [s, e]).into_iter().flatten());
            to_char_offsets(html, &mut offsets);
            let (close_start, close_end) = span.close.map(|_| (offsets[2], offsets[3])).unzip();
            Some((offsets[0], offsets[1], close_start, close_end))
        }))
    })
}

/// CHARACTER offsets in rendered `html` at which a ` dj-view="…"` attribute
/// belongs (#2981): just past the first `dj-root` attribute (and its value)
/// of every `dj-root` open tag that carries no `dj-view`, outside other
/// views' containers (#3155). `<body dj-root>` gets one only when `<body>`
/// is the page's root (#3302): the client mounts on the first `[dj-view]`,
/// so a stamp on a body that is not the root would misdirect it.
#[pyfunction]
fn dj_root_stamp_offsets(py: Python<'_>, html: &str) -> PyResult<Vec<usize>> {
    guard_panic("dj_root_stamp_offsets", move || {
        Ok(py.detach(|| {
            let mut offsets = find_dj_root_stamp_offsets(html.as_bytes());
            to_char_offsets(html, &mut offsets);
            offsets
        }))
    })
}

fn find_dj_root_stamp_offsets(bytes: &[u8]) -> Vec<usize> {
    // Just past the first `dj-root` attribute, when the tag has no `dj-view`.
    let stamp_at = |start: usize, end: usize| -> Option<usize> {
        let tag_body = &bytes[start + 1..end - 1];
        let (_, attrs) = scan_tag_body(tag_body, 0)?;
        let named = |&&(s, e, _): &&(usize, usize, usize), name: &[u8]| {
            tag_body[s..e].eq_ignore_ascii_case(name)
        };
        if attrs.iter().any(|a| named(&a, b"dj-view")) {
            return None;
        }
        let &(_, _, attr_end) = attrs.iter().find(|a| named(a, b"dj-root"))?;
        Some(start + 1 + attr_end)
    };
    let mut offsets = Vec::new();
    visit_root_candidates(bytes, |start, end, _, marks| {
        if marks.root {
            offsets.extend(stamp_at(start, end));
        }
        false
    });
    if offsets.is_empty() && find_root_open(bytes, true).is_some_and(|r| r.name == b"body") {
        // The body element carries the attributes of every `<body>` tag, the
        // first of each name winning ([`find_body_root`]): stamp the first
        // one carrying `dj-root`, unless a `<body>` tag up to it already has a
        // `dj-view`, which the body keeps.
        let mut seen_view = false;
        let mut stamp = None;
        for_each_tag(bytes, 0, |start, end| {
            let tag_body = &bytes[start + 1..end];
            if stamp.is_some()
                || tag_body.first() == Some(&b'/')
                || start_tag_name(tag_body) != b"body"
            {
                return;
            }
            let marks = root_attrs(tag_body);
            seen_view |= marks.view;
            if marks.root {
                stamp = Some(if seen_view {
                    None
                } else {
                    stamp_at(start, end + 1)
                });
            }
        });
        offsets.extend(stamp.flatten());
    }
    offsets
}

/// The root's open tag, walking `bytes` tag by tag: the first `dj-root`, else
/// (with `with_view`) the first `dj-view`, outside every other view's
/// container (an embedded child's wrapper or a lazy view, #3031), else
/// `<body>` when it carries either attribute (#3302, [`find_body_root`]).
fn find_root_open(bytes: &[u8], with_view: bool) -> Option<RootOpen> {
    let mut root = None;
    let mut first_view = None;
    visit_root_candidates(bytes, |start, end, name, marks| {
        let open = || RootOpen {
            start,
            end,
            name: name.to_vec(),
        };
        if marks.root {
            root = Some(open());
            return true;
        }
        if with_view && first_view.is_none() {
            first_view = Some(open());
        }
        false
    });
    root.or(first_view)
        .or_else(|| find_body_root(bytes, with_view))
}

/// Call `visit(start, end, name, marks)` for every open tag carrying
/// `dj-root` or `dj-view`, in document order, that is not another view's
/// container or inside one; stop when `visit` returns true. `start` is the
/// tag's `<`, `end` just past its `>`, `name` its lowercased element name.
///
/// A tag starts at `<` followed by an ASCII letter, `/` or `!`, as in the
/// HTML tokenizer; any other `<` is text (#3030). Attributes are tokenized as
/// html5ever does ([`scan_tag_body`]): a quoted value is skipped whole, so a
/// `<section dj-root>` inside `data-h="…"` is never a candidate, and a `<` or
/// a quote inside a tag name, attribute name or unquoted value is part of it,
/// so `<p x=<y dj-root>` is a `<p>` carrying `dj-root`. A tag left open at
/// EOF is discarded and ends the walk. `<html>`, `<head>` and `<body>` are
/// never visited: the VDOM's `find_root` starts inside `<body>` (#2892), and
/// `<body>` itself is the root of last resort ([`find_body_root`]). Another
/// view's container is skipped through its balancing close tag (to the end
/// of the document when it has none).
fn visit_root_candidates(
    bytes: &[u8],
    mut visit: impl FnMut(usize, usize, &[u8], RootAttrs) -> bool,
) {
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] != b'<' {
            i += 1;
            continue;
        }
        if let Some(next) = skip_raw_text_region(bytes, i) {
            // Unlike script/style, textarea is itself a supported root candidate.
            // Its contents still cannot declare another root.
            if starts_with_ci(&bytes[i..], b"<textarea") {
                if let Ok(end) = find_open_tag_end(bytes, i) {
                    let marks = root_attrs(&bytes[i + 1..end]);
                    if (marks.root || marks.view)
                        && !marks.is_embedded_wrapper()
                        && visit(i, end + 1, b"textarea", marks)
                    {
                        return;
                    }
                }
            }
            i = next;
            continue;
        }
        if !bytes
            .get(i + 1)
            .is_some_and(|&c| c.is_ascii_alphabetic() || c == b'/' || c == b'!')
        {
            i += 1;
            continue;
        }
        let Ok(j) = find_open_tag_end(bytes, i) else {
            return;
        };
        let tag_body = &bytes[i + 1..j];
        if tag_body.is_empty() || tag_body[0] == b'/' || tag_body[0] == b'!' {
            i = j + 1;
            continue;
        }
        let marks = root_attrs(tag_body);
        if !marks.root && !marks.view {
            i = j + 1;
            continue;
        }
        let name = start_tag_name(tag_body);
        if matches!(name.as_slice(), b"html" | b"head" | b"body") {
            i = j + 1;
            continue;
        }
        if marks.is_embedded_wrapper() {
            // The other view's container and its whole subtree are not ours.
            match find_root_close(bytes, j + 1, &name).map(|c| find_open_tag_end(bytes, c)) {
                Some(Ok(end)) => {
                    i = end + 1;
                    continue;
                }
                _ => return,
            }
        }
        if visit(i, j + 1, &name, marks) {
            return;
        }
        i = j + 1;
    }
}

/// The lowercased element name of a start tag's body (the bytes after `<`).
fn start_tag_name(tag_body: &[u8]) -> Vec<u8> {
    let name_end = tag_body
        .iter()
        .position(|&c| html_space(c) || c == b'/' || c == b'>')
        .unwrap_or(tag_body.len());
    tag_body[..name_end].to_ascii_lowercase()
}

/// Walk every complete tag token of `bytes` from `from` (raw text, RCDATA and
/// comments skipped as the root walk skips them), calling `visit(start, end)`
/// with the tag's `<` and `>` offsets. Stops at a tag left open at EOF, which
/// the tokenizer discards.
fn for_each_tag(bytes: &[u8], from: usize, mut visit: impl FnMut(usize, usize)) {
    let mut i = from;
    while i < bytes.len() {
        if bytes[i] != b'<' {
            i += 1;
            continue;
        }
        if let Some(next) = skip_raw_text_region(bytes, i) {
            if starts_with_ci(&bytes[i..], b"<textarea") {
                if let Ok(end) = find_open_tag_end(bytes, i) {
                    visit(i, end);
                }
            }
            i = next;
            continue;
        }
        if !bytes
            .get(i + 1)
            .is_some_and(|&c| c.is_ascii_alphabetic() || c == b'/')
        {
            i += 1;
            continue;
        }
        let Ok(j) = find_open_tag_end(bytes, i) else {
            return;
        };
        visit(i, j);
        i = j + 1;
    }
}

/// `<body>` as the root of last resort (#3302): when nothing inside the page
/// declares a root and the body element carries `dj-root` (or, with
/// `with_view`, `dj-view`) and is not itself another view's container.
///
/// The body element's attributes are those of EVERY `<body>` start tag in the
/// document: html5ever (and a browser) adds a later `<body>` tag's attributes
/// to the one body element instead of opening another, wherever the tag
/// appears, including inside an embedded child's wrapper. Its open tag is the
/// first `<body>` start tag.
fn find_body_root(bytes: &[u8], with_view: bool) -> Option<RootOpen> {
    if !contains_ascii_ci(bytes, b"<body") {
        return None;
    }
    let mut first: Option<(usize, usize)> = None;
    let mut marks = RootAttrs::default();
    for_each_tag(bytes, 0, |start, end| {
        let tag_body = &bytes[start + 1..end];
        if tag_body.first() != Some(&b'/') && start_tag_name(tag_body) == b"body" {
            first.get_or_insert((start, end + 1));
            marks = marks.merge(root_attrs(tag_body));
        }
    });
    let (start, end) = first?;
    let declares = marks.root || (with_view && marks.view);
    (declares && !marks.is_embedded_wrapper()).then(|| RootOpen {
        start,
        end,
        name: b"body".to_vec(),
    })
}

/// The `<` of the LAST complete `</body>` end tag after `from`. html5ever
/// never closes the body element early: after `</body>`, any further content
/// (another document's `</body></html>` inside an embedded child, say) is put
/// back into it, so the body's content runs to the last `</body>`.
fn find_body_close(bytes: &[u8], from: usize) -> Option<usize> {
    let mut last = None;
    for_each_tag(bytes, from, |start, end| {
        let tag_body = &bytes[start + 1..end];
        if tag_body.first() == Some(&b'/') && start_tag_name(&tag_body[1..]) == b"body" {
            last = Some(start);
        }
    });
    last
}

fn contains_ascii_ci(haystack: &[u8], needle: &[u8]) -> bool {
    haystack
        .windows(needle.len())
        .any(|w| w.eq_ignore_ascii_case(needle))
}

/// The offset of the `<` of the closing tag that balances the root element
/// opened just before `open_end`.
fn find_root_close(bytes: &[u8], open_end: usize, tag_name: &[u8]) -> Option<usize> {
    if tag_name.eq_ignore_ascii_case(b"textarea") {
        let close = find_text_region_close(bytes, open_end, tag_name)?;
        return find_open_tag_end(bytes, close).ok().map(|_| close);
    }
    // Now walk forward, balancing open/close tags of the same name, to
    // find the matching closing tag. Returns the byte offset of that
    // closing tag's `<`.
    let mut depth: usize = 1;
    let mut k = open_end;
    while k < bytes.len() {
        if bytes[k] != b'<' {
            k += 1;
            continue;
        }
        if let Some(next) = skip_raw_text_region(bytes, k) {
            k = next;
            continue;
        }
        // A `<` before anything but a letter, `/` or `!` is text, as in the
        // open search (#3030): `a < b` must not swallow the next tag.
        if !bytes
            .get(k + 1)
            .is_some_and(|&c| c.is_ascii_alphabetic() || c == b'/' || c == b'!')
        {
            k += 1;
            continue;
        }
        let m = find_open_tag_end(bytes, k).ok()?;
        let tag_body = &bytes[k + 1..m];
        if tag_body.is_empty() || tag_body[0] == b'!' {
            k = m + 1;
            continue;
        }
        let is_close = tag_body[0] == b'/';
        let name_start = if is_close { 1 } else { 0 };
        let name_end = tag_body[name_start..]
            .iter()
            .position(|&c| html_space(c) || c == b'/' || c == b'>')
            .map(|n| name_start + n)
            .unwrap_or(tag_body.len());
        let this_name = tag_body[name_start..name_end].to_ascii_lowercase();
        if this_name == tag_name {
            if is_close {
                depth -= 1;
                if depth == 0 {
                    return Some(k);
                }
            } else {
                depth += 1;
            }
        }
        k = m + 1;
    }
    None
}

/// Scan `html` and return the byte ranges of each text node that would
/// survive the VDOM parser's whitespace filter, in document order.
///
/// The returned vector mirrors the count and order of `collect_vdom_text_nodes`
/// so the Nth entry here corresponds to the Nth VDOM text node.
///
/// Special handling:
/// - Whitespace-preserving elements (`<pre>`, `<code>`, `<textarea>`):
///   all text inside them counts, including whitespace-only runs.
/// - Raw-text elements (`<script>`, `<style>`): the entire body is one
///   text node, and `<` inside is literal (not a tag). We skip to the
///   matching close tag as a single unit.
/// - Comments and doctypes: ignored.
/// - A `<script>` / `<style>` anywhere after an `<svg>` / `<math>` start
///   tag: `None`. Inside foreign content it is a foreign element whose body
///   the parser reads as markup, so treating it as one raw run miscounts;
///   with a miscount elsewhere balancing it, the 1:1 mapping sent a text
///   change to the wrong node. Whether foreign content is still open is not
///   decided from end tags: the tree builder ignores some of them (a stray
///   `</math>` inside `<svg>`, an `</svg>` under a `<div>` in
///   `foreignObject` or a `<p>` in `desc`), so counting `</svg>` closed it
///   too early. Once either start tag is seen, every later script/style
///   gets the full parse.
///
/// Each run comes with the name of the innermost element open around it in
/// the source ([`SourceOpenElements`]; `None` at the top level of `html`),
/// which callers compare with the VDOM node's parent: the tree builder moves
/// text out of a `<table>` (foster parenting), so the counts can agree while
/// the order does not. A start tag that would be foster-parented gives
/// `None`.
///
/// Returns `None` on unterminated tags or other malformed input.
fn scan_html_text_runs(html: &str) -> Option<Vec<TextRun<'_>>> {
    fn is_preserve_tag(name: &[u8]) -> bool {
        name.eq_ignore_ascii_case(b"pre")
            || name.eq_ignore_ascii_case(b"code")
            || name.eq_ignore_ascii_case(b"textarea")
    }
    fn is_raw_text_tag(name: &[u8]) -> bool {
        name.eq_ignore_ascii_case(b"script") || name.eq_ignore_ascii_case(b"style")
    }

    let bytes = html.as_bytes();
    let mut runs = Vec::new();
    let mut elements = SourceOpenElements::default();
    let mut i = 0;
    let mut preserve_depth: usize = 0;
    let mut current_start: Option<usize> = None;
    let mut current_preserve = false;
    // An `<svg>` / `<math>` start tag was seen: from here on a script/style
    // may be a foreign element (see above), so the scan gives up on one.
    let mut seen_foreign = false;

    while i < bytes.len() {
        let b = bytes[i];
        if b == b'<' {
            // Close any in-progress text run first.
            if let Some(start) = current_start.take() {
                let run = &bytes[start..i];
                let all_ws = run.iter().all(|&c| c.is_ascii_whitespace());
                if !all_ws || current_preserve {
                    runs.push((start, i, elements.innermost()));
                }
            }

            let tag_end = {
                let mut j = i + 1;
                while j < bytes.len() && bytes[j] != b'>' {
                    j += 1;
                }
                j
            };
            if tag_end >= bytes.len() {
                return None;
            }
            let tag_body = &bytes[i + 1..tag_end];
            if !tag_body.is_empty() && tag_body[0] == b'!' {
                // Comment / doctype / CDATA — no text-node effect.
                i = tag_end + 1;
                continue;
            }
            let is_close = !tag_body.is_empty() && tag_body[0] == b'/';
            let name_start = if is_close { 1 } else { 0 };
            let name_end = tag_body[name_start..]
                .iter()
                .position(|&c| c == b' ' || c == b'\t' || c == b'\n' || c == b'/' || c == b'>')
                .map(|n| name_start + n)
                .unwrap_or(tag_body.len());
            let tag_name = &tag_body[name_start..name_end];
            if !elements.take(&html[i..=tag_end]) {
                return None; // foster-parented out of a table
            }

            if !is_close {
                seen_foreign |= ["svg".as_bytes(), b"math"]
                    .iter()
                    .any(|root| starts_with_ci(tag_name, root) && tag_name.len() == root.len());
                if seen_foreign && is_raw_text_tag(tag_name) {
                    return None;
                }
            }

            if !is_close && is_raw_text_tag(tag_name) {
                // Raw-text element: body is a single text node. Find the
                // matching close tag and record the range between `>`
                // and `</tag>` as one run. `<` inside is literal.
                let body_start = tag_end + 1;
                let close_needle_upper = {
                    let mut v = b"</".to_vec();
                    v.extend(tag_name.iter().map(|c| c.to_ascii_lowercase()));
                    v
                };
                let mut search_pos = body_start;
                let close_at = loop {
                    if search_pos >= bytes.len() {
                        return None; // unterminated raw-text element
                    }
                    if bytes[search_pos] == b'<'
                        && starts_with_ci(&bytes[search_pos..], &close_needle_upper)
                    {
                        break search_pos;
                    }
                    search_pos += 1;
                };
                // Only emit a run if non-empty.
                if close_at > body_start {
                    runs.push((body_start, close_at, elements.innermost()));
                }
                // Skip past the close tag: find '>' after close_at.
                let mut k = close_at;
                while k < bytes.len() && bytes[k] != b'>' {
                    k += 1;
                }
                if k >= bytes.len() {
                    return None;
                }
                elements.take(&html[close_at..=k]);
                i = k + 1;
                continue;
            }

            if is_preserve_tag(tag_name) {
                if is_close {
                    preserve_depth = preserve_depth.saturating_sub(1);
                } else {
                    preserve_depth += 1;
                }
            }
            i = tag_end + 1;
            continue;
        }

        if current_start.is_none() {
            current_start = Some(i);
            current_preserve = preserve_depth > 0;
        }
        i += 1;
    }

    // Trailing run (document ends with text, no closing tag).
    if let Some(start) = current_start {
        let run = &bytes[start..i];
        let all_ws = run.iter().all(|&c| c.is_ascii_whitespace());
        if !all_ws || current_preserve {
            runs.push((start, i, elements.innermost()));
        }
    }

    Some(runs)
}

/// A text run of [`scan_html_text_runs`]: its byte range and the innermost
/// element open around it in the source.
type TextRun<'a> = (usize, usize, Option<&'a str>);

/// Do the scanned `runs` and the VDOM's text `nodes` (from
/// [`collect_vdom_text_nodes`]) correspond one for one? The counts must
/// agree, and each node that is not whitespace-only must sit in an element
/// named like the innermost element open around its run (`vdom` itself for
/// a run at the top level of the scanned range). Matching counts alone let
/// foster-parented text pair with another node.
fn runs_match_text_nodes(
    runs: &[TextRun<'_>],
    nodes: &[(Vec<usize>, String, String)],
    vdom: &VNode,
) -> bool {
    runs.len() == nodes.len()
        && runs
            .iter()
            .zip(nodes)
            .all(|(&(_, _, open), (path, text, _))| {
                if is_html_whitespace_only(text) {
                    return true;
                }
                let parent = path
                    .split_last()
                    .and_then(|(_, parent_path)| get_vdom_node(vdom, parent_path));
                match (parent, open) {
                    (Some(parent), Some(open)) => parent.tag.eq_ignore_ascii_case(open),
                    (Some(_), None) => path.len() == 1,
                    (None, _) => false,
                }
            })
}

/// Build the sorted `(html_start, html_end, path)` index
/// used by `try_text_region_fast_path`. Returns empty if HTML and VDOM
/// text-node counts don't agree (e.g. due to `<script>`/`<style>` in
/// the document, which the scanner refuses to count).
fn build_text_node_index(html: &str, vdom: &VNode) -> Vec<TextNodeEntry> {
    // The VDOM is rooted at [dj-root] / [dj-view], so only text nodes
    // INSIDE that element are in the VDOM. When the template extends a
    // base, the pre-hydration HTML may include `<html><head><title>…`
    // before dj-root and `<footer>`/`<script>` siblings after it — all
    // of which have text the VDOM doesn't. Restrict the scanner's range
    // to the dj-root element's interior to keep the 1:1 mapping.
    let (scan_from, scan_to) = find_dj_root_content_range(html).unwrap_or((0, html.len()));
    let Some(runs) = scan_html_text_runs(&html[scan_from..scan_to]) else {
        return Vec::new();
    };
    let mut vdom_nodes: Vec<(Vec<usize>, String, String)> = Vec::new();
    collect_vdom_text_nodes(vdom, &mut vec![], &mut vdom_nodes);

    if !runs_match_text_nodes(&runs, &vdom_nodes, vdom) {
        // Scanner and VDOM walker disagreed on count or placement —
        // fast-path can't trust the 1:1 mapping. Fall through to full
        // html5ever parse.
        return Vec::new();
    }
    let runs: Vec<(usize, usize)> = runs
        .into_iter()
        .map(|(s, e, _)| (s + scan_from, e + scan_from))
        .collect();

    let mut index = Vec::with_capacity(runs.len());
    for ((html_start, html_end), (path, _text, _djust_id)) in runs.into_iter().zip(vdom_nodes) {
        let Ok(path) = path.into_iter().map(u32::try_from).collect() else {
            return Vec::new();
        };
        index.push(TextNodeEntry {
            html_start,
            html_end,
            path,
        });
    }
    index
}

fn build_fragment_text_map(
    fragments: &[String],
    vdom: &VNode,
    full_html: &str,
) -> HashMap<usize, (Vec<usize>, String)> {
    let mut map = HashMap::new();

    // Collect all text nodes from the VDOM with their paths
    let mut text_nodes: Vec<(Vec<usize>, String, String)> = Vec::new(); // (path, text, djust_id)
    collect_vdom_text_nodes(vdom, &mut vec![], &mut text_nodes);

    // Position-aware fragment→text-node matching (#1617).
    //
    // Content equality is fundamentally insufficient as a key: a fragment
    // adjacent to literal template text (e.g. `{{ x }} online`) renders as
    // `"1"`, but html5ever's parse of `<span>1 online</span>` produces ONE
    // text node with content `"1 online"`. The fragment `"1"` does not
    // equal `"1 online"`, so a content-equality loop walks past the chip
    // and matches an unrelated sibling text node whose content happens to
    // equal `"1"`. The `SetText` patch then lands on the wrong path.
    //
    // The fix maps each fragment by its byte position in the assembled HTML
    // (`fragments.concat() == full_html` by construction in
    // render_nodes_collecting) to the text node whose HTML range CONTAINS
    // the fragment, claiming the map entry only when the fragment IS the
    // entire text node (full coverage). Partial-overlap fragments
    // (variable + adjacent literal) intentionally omit the entry; the
    // caller falls through to the byte-level `text_region_fast_path`,
    // which is already sound for that scenario.
    //
    // The #1529 collapse (two variables with identical baselines mapping
    // onto the same text node) is also defeated by position-aware lookup
    // — distinct fragments live at distinct byte positions, so there is
    // no need for a separate `claimed` tracker.

    // Compute each fragment's byte offset in the assembled HTML.
    let mut frag_starts: Vec<usize> = Vec::with_capacity(fragments.len());
    let mut cursor = 0;
    for f in fragments {
        frag_starts.push(cursor);
        cursor += f.len();
    }

    // Build a text-node byte-range index using the same primitive as
    // build_text_node_index (above) — scan_html_text_runs restricted to
    // the dj-root interior.
    let (root_start, root_end) =
        find_dj_root_content_range(full_html).unwrap_or((0, full_html.len()));
    let runs = match scan_html_text_runs(&full_html[root_start..root_end]) {
        Some(r) => r,
        // Unparseable — return empty map; caller falls through to the
        // text_region_fast_path or full html5ever parse.
        None => return map,
    };
    // Defensive: if scanner and VDOM walker disagree on count or
    // placement, the 1:1 mapping isn't trustworthy. Same fallback as
    // build_text_node_index.
    if !runs_match_text_nodes(&runs, &text_nodes, vdom) {
        return map;
    }
    let runs: Vec<(usize, usize)> = runs
        .into_iter()
        .map(|(s, e, _)| (s + root_start, e + root_start))
        .collect();

    for (idx, frag) in fragments.iter().enumerate() {
        // Only map text-only fragments (no HTML tags).
        if frag.contains('<') || frag.is_empty() {
            continue;
        }
        let frag_start = frag_starts[idx];
        let frag_end = frag_start + frag.len();
        // Locate the text node whose HTML byte range contains this
        // fragment. Linear scan is fine — text-node counts per render
        // are O(dozens) in practice, and `runs` is in document order.
        for (i, &(rs, re)) in runs.iter().enumerate() {
            if rs <= frag_start && frag_end <= re {
                // Only claim when the fragment IS the entire text node.
                // Partial-overlap cases (e.g. `{{ x }} online`) fall
                // through to text_region_fast_path, which is byte-level
                // correct for them.
                if rs == frag_start && re == frag_end {
                    let (path, _text, djust_id) = &text_nodes[i];
                    map.insert(idx, (path.clone(), djust_id.clone()));
                }
                break;
            }
        }
    }

    map
}

fn collect_vdom_text_nodes(
    node: &VNode,
    current_path: &mut Vec<usize>,
    entries: &mut Vec<(Vec<usize>, String, String)>,
) {
    for (i, child) in node.children.iter().enumerate() {
        current_path.push(i);
        // Only collect true text nodes. Comment nodes also have `text` set
        // (to store the comment body), so filter by `is_text()` to avoid
        // miscounting — e.g. `<!--dj-if-->` placeholders would otherwise
        // shift every subsequent text ordinal by one.
        if child.is_text() {
            if let Some(ref text) = child.text {
                // #2999: a whitespace-only text node outside a
                // whitespace-preserving parent is a kept inter-inline space
                // (always `" "`). `scan_html_text_runs` never emits a run for
                // whitespace-only text outside `pre`/`code`/`textarea`, so
                // counting these here would break the 1:1 run↔node mapping
                // and disable both text fast paths. Leaving them out also
                // means no fast path ever targets one — a change to such a
                // node goes through the full parse, which re-applies the
                // collapse rule.
                let preserving_parent = matches!(
                    node.tag.as_str(),
                    "pre" | "code" | "textarea" | "script" | "style"
                );
                if preserving_parent || !is_html_whitespace_only(text) {
                    let djust_id = child.djust_id.clone().unwrap_or_default();
                    entries.push((
                        current_path.clone(),
                        String::from(text.clone()),
                        String::from(djust_id),
                    ));
                }
            }
        } else {
            collect_vdom_text_nodes(child, current_path, entries);
        }
        current_path.pop();
    }
}

fn get_vdom_node<'a>(vdom: &'a VNode, path: &[usize]) -> Option<&'a VNode> {
    let mut node = vdom;
    for &i in path {
        node = node.children.get(i)?;
    }
    Some(node)
}

fn get_vdom_node_mut<'a>(vdom: &'a mut VNode, path: &[usize]) -> Option<&'a mut VNode> {
    let mut node = vdom;
    for &idx in path {
        node = node.children.get_mut(idx)?;
    }
    Some(node)
}

/// A path map from the template parser as a Python `dict[str, list[str]]`, or
/// its parse error as a `ValueError`. Shared by the two path extractors.
fn paths_map_to_py(
    py: Python,
    vars_map: djust_core::Result<std::collections::HashMap<String, Vec<String>>>,
) -> PyResult<Py<PyAny>> {
    // Call Rust template parser
    let vars_map = vars_map.map_err(|e| {
        PyErr::new::<pyo3::exceptions::PyValueError, _>(format!("Template parsing error: {e}"))
    })?;

    // Convert Rust HashMap to Python dict
    let py_dict = PyDict::new(py);
    for (key, paths) in vars_map {
        let py_list = PyList::new(py, paths.iter().map(|s| s.as_str()))?;
        py_dict.set_item(key, py_list)?;
    }

    Ok(py_dict.into())
}

#[pyfunction(name = "extract_template_variables")]
fn extract_template_variables_py(py: Python, template: String) -> PyResult<Py<PyAny>> {
    guard_panic("extract_template_variables_py", move || {
        paths_map_to_py(py, djust_templates::extract_template_variables(&template))
    })
}

/// The context names a page may read, or `None` when part of it may read any
/// name (#4408). See `djust_templates::inheritance::extract_context_reads`.
#[pyfunction(name = "extract_context_reads", signature = (template, template_dirs=Vec::new(), template_name=None))]
fn extract_context_reads_py(
    template: String,
    template_dirs: Vec<String>,
    template_name: Option<String>,
) -> PyResult<Option<Vec<String>>> {
    guard_panic("extract_context_reads_py", move || {
        let dirs: Vec<PathBuf> = template_dirs.iter().map(PathBuf::from).collect();
        djust_templates::inheritance::extract_context_reads(
            &template,
            &dirs,
            template_name.as_deref(),
        )
        .map_err(|e| {
            PyErr::new::<pyo3::exceptions::PyValueError, _>(format!("Template parsing error: {e}"))
        })
    })
}

/// The item-key reads (`dictsort:'k'`, `regroup ... by k`) nothing else in the
/// template reads, per root (#3919). See
/// `djust_templates::parser::extract_item_key_only_reads`.
#[pyfunction(name = "extract_item_key_only_reads")]
fn extract_item_key_only_reads_py(py: Python, template: String) -> PyResult<Py<PyAny>> {
    guard_panic("extract_item_key_only_reads_py", move || {
        paths_map_to_py(py, djust_templates::extract_item_key_only_reads(&template))
    })
}

/// The item-key reads (`dictsort:'k'`) something else in the template also reads, per root
/// (#4267). See `djust_templates::parser::extract_printed_item_key_reads`.
#[pyfunction(name = "extract_printed_item_key_reads")]
fn extract_printed_item_key_reads_py(py: Python, template: String) -> PyResult<Py<PyAny>> {
    guard_panic("extract_printed_item_key_reads_py", move || {
        paths_map_to_py(
            py,
            djust_templates::extract_printed_item_key_reads(&template),
        )
    })
}

/// The paths each context name reads itself, without a `{% for %}` loop
/// variable's reads filed under its iterable (#4258). See
/// `djust_templates::parser::extract_own_reads`.
#[pyfunction(name = "extract_own_reads")]
fn extract_own_reads_py(py: Python, template: String) -> PyResult<Py<PyAny>> {
    guard_panic("extract_own_reads_py", move || {
        paths_map_to_py(py, djust_templates::extract_own_reads(&template))
    })
}

/// Collect the set of fields bound via static `dj-model="<field>"` from a raw
/// template source string (and any `{% include %}`d templates resolvable in
/// `template_dirs`).
///
/// This is the module-level companion to [`RustLiveViewBackend::dj_model_fields`]
/// for callers that have a template source but no live `RustLiveView` — notably
/// embedded `{% live_render %}` children, whose dj-model allowlist must be
/// derived from the CHILD's own template source (its events gate against the
/// child's `_dj_model_fields`).
///
/// Security (CWE-915, finding #3): the values come from the parsed template
/// AST's `Node::Text` literals — developer-authored template text immune to
/// rendered-output poisoning. A dynamic `dj-model="{{ field }}"` is not captured
/// (fail-closed). A parse error or unresolvable include yields no fields for
/// that branch (fail-closed) — it never widens the allowlist.
#[pyfunction(name = "dj_model_fields_from_template")]
#[pyo3(signature = (template_source, template_dirs=None))]
fn dj_model_fields_from_template(
    template_source: String,
    template_dirs: Option<Vec<String>>,
) -> PyResult<Vec<String>> {
    guard_panic("dj_model_fields_from_template", move || {
        use djust_templates::inheritance::FilesystemTemplateLoader;
        let dirs: Vec<PathBuf> = template_dirs
            .unwrap_or_default()
            .into_iter()
            .map(PathBuf::from)
            .collect();
        let loader = FilesystemTemplateLoader::new(dirs);
        // Fail-closed: any error leaves the auto-allowlist empty rather than
        // over-allowing (the explicit allowed_model_fields path still applies).
        Ok(
            djust_templates::extract_dj_model_fields(&template_source, Some(&loader))
                .unwrap_or_default(),
        )
    })
}

/// Resolve parsed literal relative includes against a named template.
#[pyfunction]
fn resolve_relative_template_includes(source: &str, template_name: &str) -> PyResult<String> {
    guard_panic("resolve_relative_template_includes", || {
        djust_templates::inheritance::rewrite_relative_includes(source, template_name)
            .map_err(Into::into)
    })
}

/// Compute the canonical 8-hex template-source hash from a raw source
/// string, without instantiating a [`RustLiveViewBackend`]. Used by the
/// Python state-backend cache-key construction in
/// `python/djust/mixins/rust_bridge.py` — the cache lookup happens
/// BEFORE a Rust view exists, so we need a module-level entry point.
///
/// The same hash powers `<!--dj-if id="if-<prefix>-N"-->` marker IDs
/// from `parse_with_source` (Foundation 1 of #1358) and the
/// per-template cache-key slot (#1362 section 1). Both consumers flow
/// through `djust_templates::parser::template_hash_hex` so they cannot
/// drift.
#[pyfunction]
fn compute_template_hash(source: &str) -> PyResult<String> {
    guard_panic("compute_template_hash", move || {
        Ok(djust_templates::parser::template_hash_hex(source))
    })
}

/// `_rust.crosses_as_encoded` — the Python export of
/// [`djust_core::crosses_as_encoded`] (#2477/#2489).
///
/// A thin wrapper by design: the question is "does this object cross into the
/// renderer as a `Value::Encoded`", and it is answered next to the arms that
/// decide it. `djust.serialization.normalize_django_value` consults it at its
/// FINAL fallback, so the LiveView path stops stringifying the objects the
/// conversion carries exactly.
///
/// A test-only sibling, `crosses_as_encoded_by_conversion`, runs the REAL
/// conversion and reports the same bit — the differential between the two is
/// what keeps the cheap probe from drifting (#1646), and is swept over the
/// whole shape corpus by
/// `python/tests/test_opaque_collections_2477_2489.py`.
#[pyfunction]
fn crosses_as_encoded(obj: &Bound<'_, PyAny>) -> PyResult<bool> {
    guard_panic("crosses_as_encoded", move || {
        Ok(djust_core::crosses_as_encoded(obj))
    })
}

/// The same bit, decided by RUNNING `impl FromPyObject for Value` (#2477/#2489).
///
/// The reference [`crosses_as_encoded`] is checked against, and NOT what
/// production calls: converting an object eagerly walks its whole graph —
/// through a presenter's `__dict__` into a raw `QuerySet` and `Manager` and
/// down through theirs — which is work the render path never does and which
/// overflowed the stack when the production predicate was written this way.
/// Exposed so the differential is a real comparison rather than an assertion
/// that the probe agrees with itself, and documented so the next author does
/// not "simplify" production onto it.
#[pyfunction]
fn crosses_as_encoded_by_conversion(obj: &Bound<'_, PyAny>) -> PyResult<bool> {
    guard_panic("crosses_as_encoded_by_conversion", move || {
        Ok(matches!(
            obj.extract::<djust_core::Value>(),
            Ok(djust_core::Value::Encoded(_))
        ))
    })
}

/// Return the registered raw-block closing tag in the active registry scope.
#[pyfunction]
fn raw_block_end_tag(name: &str) -> Option<String> {
    djust_templates::registry::raw_block_handler_exists(name)
}

// Declared free-threaded-safe (#1432). A full thread-safety audit of every
// global (`static`/`Lazy`/`OnceLock`), `#[pyclass]`, cross-thread
// `Py<T>`/`Py<PyAny>`, the template registries, and
// the recursive Python<->Rust converters found no shared mutable state
// reachable through `_rust` that lacks correct synchronization. With
// `gil_used = false`, CPython will NOT auto-re-enable the GIL on import
// under free-threaded interpreters (3.13t/3.14t) -- meaning a future PR
// that introduces unsynchronized shared mutable state silently becomes a
// data race. `crates/djust_templates/tests/free_threaded_safety.rs` and
// `crates/djust_vdom/tests/free_threaded_safety.rs` are the regression
// guards. The audit checklist and findings are recorded on issue #1432.
#[pymodule(gil_used = false)]
fn _rust(m: &Bound<'_, PyModule>) -> PyResult<()> {
    // Match Django's version-specific loop context on every renderer entry,
    // including direct Rust bindings and worker threads. Django is a required
    // dependency, and its version is fixed for the lifetime of the process.
    let django_version = m.py().import("django")?.getattr("VERSION")?;
    let django_major: u32 = django_version.get_item(0)?.extract()?;
    djust_templates::renderer::set_django_forloop_length(django_major >= 6);
    djust_templates::parser::set_django_partials(django_major >= 6);

    m.add_class::<RustLiveViewBackend>()?;
    m.add_class::<SharedRender>()?;
    m.add_class::<CompiledTemplate>()?;
    // #2731: the shape a `Value::Encoded` takes for a bridged Django tag
    // handler. Registered so its declared `module = "djust._rust"` resolves —
    // `repr()`, `pickle` and every "what type is this?" tool follow that path,
    // and an unregistered class makes all of them point at nothing (PR #2734
    // review). It has no `#[new]`, so registering exposes a NAME, not a
    // constructor: only `value_into_handler_pyobject` builds one.
    m.add_class::<djust_core::TemplateObject>()?;
    m.add_class::<djust_core::LazyBlock>()?;
    m.add_function(wrap_pyfunction!(render_template, m)?)?;
    m.add_function(wrap_pyfunction!(render_template_with_dirs, m)?)?;
    m.add_function(wrap_pyfunction!(compile_template, m)?)?;
    m.add_function(wrap_pyfunction!(template_cache_contains, m)?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry_scope::new_registry_namespace,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry_scope::set_registry_namespace,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry_scope::current,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(registry_entry_is_local, m)?)?;
    m.add_function(wrap_pyfunction!(release_registry_namespace, m)?)?;
    m.add_function(wrap_pyfunction!(registry_generation, m)?)?;
    m.add_function(wrap_pyfunction!(template_compiled_at_generation, m)?)?;
    m.add_function(wrap_pyfunction!(render_markdown_py, m)?)?;
    m.add_function(wrap_pyfunction!(diff_html, m)?)?;
    m.add_function(wrap_pyfunction!(inter_tag_whitespace_edits, m)?)?;
    m.add_function(wrap_pyfunction!(fold_html_whitespace, m)?)?;
    m.add_function(wrap_pyfunction!(strip_html_comments_and_whitespace, m)?)?;
    m.add_function(wrap_pyfunction!(fold_html_whitespace_edits, m)?)?;
    m.add_function(wrap_pyfunction!(authored_lazy_elements, m)?)?;
    m.add_function(wrap_pyfunction!(template_needs_provenance, m)?)?;
    m.add_function(wrap_pyfunction!(
        template_needs_authenticated_partial_root,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(child_wrapper_opening_end, m)?)?;
    m.add_function(wrap_pyfunction!(set_deferred_child_scope, m)?)?;
    m.add_function(wrap_pyfunction!(child_render_regions, m)?)?;
    m.add_function(wrap_pyfunction!(authenticated_root_shell, m)?)?;
    m.add_function(wrap_pyfunction!(
        provenance_edits::normalize_provenance_whitespace,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        provenance_edits::collapse_provenance_whitespace,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(provenance_edits::lazy_authority_spans, m)?)?;
    m.add_function(wrap_pyfunction!(root_content_range, m)?)?;
    m.add_function(wrap_pyfunction!(root_element_span, m)?)?;
    m.add_function(wrap_pyfunction!(dj_root_stamp_offsets, m)?)?;
    m.add_function(wrap_pyfunction!(collapse_inter_tag_whitespace, m)?)?;
    m.add_function(wrap_pyfunction!(fast_json_dumps, m)?)?;
    // Native plain-data & structural content digests for change detection (#4325, #4528).
    m.add_function(wrap_pyfunction!(fingerprint::plain_digest, m)?)?;
    m.add_function(wrap_pyfunction!(fingerprint::structural_digest, m)?)?;
    m.add_function(wrap_pyfunction!(render_shape::render_shape_walk, m)?)?;
    // CPython's per-class version tag, for ClassSnapshot.fresh (#4400).
    m.add_function(wrap_pyfunction!(type_version::type_version_tag, m)?)?;
    m.add_function(wrap_pyfunction!(fingerprint::digest_rows_changed, m)?)?;
    m.add_function(wrap_pyfunction!(fingerprint::digest_rows_diff, m)?)?;
    m.add_function(wrap_pyfunction!(
        fingerprint::_set_plain_digest_sabotage,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(resolve_template_inheritance, m)?)?;
    m.add_function(wrap_pyfunction!(resolve_relative_template_includes, m)?)?;
    m.add_function(wrap_pyfunction!(compute_template_hash, m)?)?;
    m.add_function(wrap_pyfunction!(crosses_as_encoded, m)?)?;
    m.add_function(wrap_pyfunction!(crosses_as_encoded_by_conversion, m)?)?;
    // This build asks `djust.serialization._protect_sidecar_walk` (the leaf floor PLUS the model
    // forms) after every segment of a template path (#3790). An older extension asks the leaf floor
    // only, so a Python that has the form arms loses them silently; `DjustConfig.ready()` reads this
    // name and says so.
    m.add("WALK_FLOOR_COVERS_FORMS", true)?;
    // The conversion's recursion ceiling (#2624), exported so the test that
    // pins it against the worker-stack measurement reads the real constant.
    m.add("MAX_CONVERSION_DEPTH", djust_core::MAX_CONVERSION_DEPTH)?;
    // The VDOM's element-nesting limit, exported so the tests pin the
    // boundary against the real constant.
    m.add("MAX_VDOM_DEPTH", djust_vdom::MAX_VDOM_DEPTH)?;
    // How many block quotes / lists / list items the Markdown renderer keeps
    // open at once, exported so the tests read the real constant.
    m.add("MAX_MD_NESTING", djust_templates::markdown::MAX_MD_NESTING)?;
    m.add_function(wrap_pyfunction!(set_active_timezone, m)?)?;
    m.add_function(wrap_pyfunction!(active_timezone_name, m)?)?;
    m.add_function(wrap_pyfunction!(set_number_format, m)?)?;
    m.add_function(wrap_pyfunction!(active_number_format, m)?)?;
    m.add_function(wrap_pyfunction!(active_unlocalized_number_format, m)?)?;
    m.add_function(wrap_pyfunction!(dj_model_fields_from_template, m)?)?;
    m.add_function(wrap_pyfunction!(clear_dj_model_fields_cache, m)?)?;
    m.add_function(wrap_pyfunction!(set_dj_model_gate_shared, m)?)?;
    m.add_function(wrap_pyfunction!(dj_model_recording_active, m)?)?;
    m.add_function(wrap_pyfunction!(record_dj_model_bindings, m)?)?;

    // Render environment (ADR-029)
    m.add_class::<RenderEnvPy>()?;

    // JIT auto-serialization
    m.add_function(wrap_pyfunction!(extract_template_variables_py, m)?)?;
    m.add_function(wrap_pyfunction!(extract_context_reads_py, m)?)?;
    m.add_function(wrap_pyfunction!(extract_item_key_only_reads_py, m)?)?;
    m.add_function(wrap_pyfunction!(extract_printed_item_key_reads_py, m)?)?;
    m.add_function(wrap_pyfunction!(extract_own_reads_py, m)?)?;
    m.add_function(wrap_pyfunction!(serialize_queryset_py, m)?)?;
    m.add_function(wrap_pyfunction!(serialize_context_py, m)?)?;

    // Fast model serialization (N+1 prevention)
    m.add_function(wrap_pyfunction!(
        model_serializer::serialize_models_fast,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        model_serializer::serialize_models_to_list,
        m
    )?)?;

    // `{% load app_tags %}` library loader hook (#2547)
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::register_library_loader,
        m
    )?)?;
    // Raw-block handlers, the `_("…")` translator, and the scope hooks (#2558)
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::register_raw_block_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::unregister_raw_block_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::has_raw_block_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(raw_block_end_tag, m)?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::clear_raw_block_tag_handlers,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::register_translator,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::clear_translator,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::arm_scope_tags,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::register_language_scope_hooks,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::register_timezone_scope_hooks,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::clear_library_loader,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::has_library_loader,
        m
    )?)?;

    // Tag handler registry for custom template tags (url, static, etc.)
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::register_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::unregister_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::has_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::get_registered_tags,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::clear_tag_handlers,
        m
    )?)?;

    // Block tag handler registry for block tags with children (modal, card, etc.)
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::register_block_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::unregister_block_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::has_block_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::block_tag_handler_emits_body,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::clear_block_tag_handlers,
        m
    )?)?;

    // Assign tag handler registry (context-mutating tags). Returns a
    // dict that's merged into the context rather than HTML.
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::register_assign_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::unregister_assign_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::has_assign_tag_handler,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::registry::clear_assign_tag_handlers,
        m
    )?)?;

    // Custom filter registry (project-defined ``@register.filter`` callables) — #1121.
    // Bridges Django's per-app filter libraries into the Rust template engine.
    m.add_function(wrap_pyfunction!(
        djust_templates::filter_registry::register_custom_filter,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::filter_registry::unregister_custom_filter,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::filter_registry::has_custom_filter,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::filter_registry::clear_custom_filters,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        djust_templates::filter_registry::get_registered_custom_filters,
        m
    )?)?;

    Ok(())
}

/// Entry points for this crate's Rust tests: build a backend, feed it a
/// Rust-built state map and render it, with no Python object involved.
#[cfg(test)]
impl RustLiveViewBackend {
    pub(crate) fn new_rust(template_source: String) -> Self {
        Self::new(template_source, None)
    }

    pub(crate) fn update_state_rust(&mut self, updates: HashMap<String, Value>) {
        self.apply_state_update(updates)
    }

    pub(crate) fn render_rust(&mut self) -> Result<String, djust_core::DjangoRustError> {
        self.render()
            .map_err(|e| djust_core::DjangoRustError::TemplateError(e.to_string()))
    }
}

#[cfg(test)]
mod rendered_root_span_tests {
    //! The rendered-HTML root API Python calls: the element span (with and
    //! without `dj-view` candidates) and the `dj-view` stamp offsets.
    use super::{find_dj_root_stamp_offsets, find_root_span, to_char_offsets};

    fn stamped(html: &str) -> String {
        let mut out = html.to_string();
        for at in find_dj_root_stamp_offsets(html.as_bytes())
            .into_iter()
            .rev()
        {
            out.insert_str(at, " dj-view=\"V\"");
        }
        out
    }

    #[test]
    fn the_stamp_follows_the_first_dj_root_attribute() {
        assert_eq!(
            stamped("<div dj-root>x</div>"),
            "<div dj-root dj-view=\"V\">x</div>"
        );
        assert_eq!(
            stamped("<main class=a dj-root='r' dj-root id=m>x</main>"),
            "<main class=a dj-root='r' dj-view=\"V\" dj-root id=m>x</main>"
        );
        // Every dj-root of this view, not only the root; none that has a dj-view.
        assert_eq!(
            stamped("<div dj-root>a</div><p dj-root>b</p><i dj-root dj-view=\"W\">c</i>"),
            "<div dj-root dj-view=\"V\">a</div><p dj-root dj-view=\"V\">b</p><i dj-root dj-view=\"W\">c</i>"
        );
        // A '<' in the tag name or an unquoted value is part of it (html5ever).
        assert_eq!(
            stamped("<div<x dj-root>m</div<x>"),
            "<div<x dj-root dj-view=\"V\">m</div<x>"
        );
        // Text, values and other views' containers are not this view's roots (#2663, #2981, #3155).
        for html in [
            "<script>'<div dj-root>'</script><!-- <div dj-root> -->",
            "<p title=\"<div dj-root>\">x</p>",
            "<div dj-view data-djust-embedded=\"c\"><div dj-root>c</div></div>",
            "<p>x</p><div dj-root title=\"open>",
        ] {
            assert_eq!(stamped(html), html);
        }
    }

    #[test]
    fn the_body_is_stamped_only_as_the_root() {
        // #3302: a body that is not the root is left alone.
        let html = "<body dj-root><main dj-view=\"x.V\">m</main></body>";
        assert_eq!(stamped(html), html);
        assert_eq!(
            stamped("<body dj-root><p>x</p></body>"),
            "<body dj-root dj-view=\"V\"><p>x</p></body>"
        );
        // The body takes the attributes of every <body> tag: the one carrying
        // dj-root gets the stamp, and none when any of them has a dj-view.
        // The body takes the attributes of every <body> tag, the first of each
        // name winning: the first tag carrying dj-root gets the stamp, unless
        // a dj-view comes first.
        assert_eq!(
            stamped("<body><div dj-view data-djust-embedded=\"c\"><body dj-root>c</body></div></body>"),
            "<body><div dj-view data-djust-embedded=\"c\"><body dj-root dj-view=\"V\">c</body></div></body>"
        );
        assert_eq!(
            stamped("<body dj-root><div dj-view data-djust-embedded=\"c\"><body dj-view=\"c.V\">c</body></div></body>"),
            "<body dj-root dj-view=\"V\"><div dj-view data-djust-embedded=\"c\"><body dj-view=\"c.V\">c</body></div></body>"
        );
        let html = "<body dj-view=\"x.V\"><p>x</p><body dj-root></body>";
        assert_eq!(stamped(html), html);
    }

    #[test]
    fn dj_root_only_ignores_dj_view_candidates() {
        let span = |html: &str, with_view| {
            find_root_span(html.as_bytes(), with_view).map(|s| (s.open_start, s.open_end, s.close))
        };
        assert_eq!(span("<div dj-view>x</div>", false), None);
        assert_eq!(span("<body dj-view><p>x</p></body>", false), None);
        let html = "<nav dj-view>n</nav><main dj-root>m</main>";
        assert_eq!(span(html, false), Some((20, 34, Some((35, 42)))));
        assert_eq!(span(html, true), span(html, false));
        assert_eq!(
            span("<div dj-view>x</div>", true),
            Some((0, 13, Some((14, 20))))
        );
        assert_eq!(span("<div dj-root>never closed", true), Some((0, 13, None)));
    }

    #[test]
    fn offsets_are_python_string_indices() {
        let html = "<p>\u{e9} \u{6f22}</p><div dj-root>\u{e4}</div>";
        let span = find_root_span(html.as_bytes(), true).unwrap();
        let (close_start, close_end) = span.close.unwrap();
        let mut offsets = [span.open_start, span.open_end, close_start, close_end];
        to_char_offsets(html, &mut offsets);
        let chars: Vec<char> = html.chars().collect();
        let text = |a: usize, b: usize| chars[a..b].iter().collect::<String>();
        assert_eq!(text(offsets[0], offsets[1]), "<div dj-root>");
        assert_eq!(text(offsets[1], offsets[2]), "\u{e4}");
        assert_eq!(text(offsets[2], offsets[3]), "</div>");
    }
}

#[cfg(test)]
mod dj_root_selection_3031 {
    //! One root-selection rule on every Rust locator (#3031), pinned against
    //! the corpus the Python locator and VDOM tests read too
    //! (`python/tests/fixtures/root_selection_3031.json`): the element
    //! carrying `data-expect-root` is the root, and `root: null` means none.
    //!
    //! The rule: a root belongs to the view that rendered it, so an embedded
    //! child's wrapper (`dj-view` + `data-djust-embedded`) and its subtree are
    //! never the parent's root; among the rest, the first `dj-root` beats the
    //! first `dj-view`. `<body>` carrying either attribute is the root of last
    //! resort (#3302): used only when nothing inside it declares a root.
    //! `<html>` and `<head>` never are.
    //!
    //! Where bytes could be read two ways, html5ever decides: a corpus
    //! `content` is checked against the children html5ever gives the root.
    use super::{find_dj_root_content_range, find_root_open, find_root_span};
    use djust_vdom::{parse_html, parser::parse_html_fragment, VNode};
    use serde_json::Value;

    /// A node as html5ever built it, without the dj-ids the parse assigns.
    fn shape(node: &VNode, out: &mut String) {
        if node.tag == "#text" {
            out.push_str(&format!("{:?}", node.text.as_deref().unwrap_or("")));
            return;
        }
        let attrs: Vec<_> = node.attrs.iter().filter(|(k, _)| *k != "dj-id").collect();
        out.push_str(&format!("<{} {attrs:?}>", node.tag));
        for child in &node.children {
            shape(child, out);
        }
        out.push_str(&format!("</{}>", node.tag));
    }

    fn shapes(nodes: &[VNode]) -> String {
        let mut out = String::new();
        for node in nodes {
            shape(node, &mut out);
        }
        out
    }

    /// The root's children as html5ever builds the page, and as it builds
    /// `content` inside an element named like the root: the same when the
    /// scanner's range is the root's content.
    fn html5ever_children(html: &str, content: &str) -> (String, String) {
        let root = parse_html(html).expect("page parses");
        let inner = parse_html_fragment(content, &root.tag).expect("content parses");
        (shapes(&root.children), shapes(&inner))
    }

    const MARK: &str = "data-expect-root";

    fn corpus() -> Vec<Value> {
        let raw = include_str!("../../../python/tests/fixtures/root_selection_3031.json");
        let doc: Value = serde_json::from_str(raw).expect("corpus is valid JSON");
        doc["cases"].as_array().expect("cases").clone()
    }

    /// Locators the corpus marks as known NOT to reach the expected root on a page.
    fn diverges(case: &Value, locator: &str) -> bool {
        case["diverges"]
            .as_array()
            .is_some_and(|l| l.iter().any(|v| v == locator))
    }

    #[test]
    fn the_text_scanner_picks_the_corpus_root() {
        for case in corpus() {
            let name = case["name"].as_str().unwrap();
            let html = case["html"].as_str().unwrap();
            let picked = find_root_open(html.as_bytes(), true).map(|r| &html[r.start..r.end]);
            let expects_root = case["root"].as_bool().unwrap_or(false);
            let got_expected = if expects_root {
                picked.is_some_and(|tag| tag.contains(MARK))
            } else {
                picked.is_none() && find_dj_root_content_range(html).is_none()
            };
            if diverges(&case, "scanner") {
                // A known leftover that predates #3031, pinned so a change is noticed.
                assert!(!got_expected, "{name}: now agrees, drop it from `diverges`");
            } else {
                assert!(got_expected, "{name}: picked {picked:?}");
            }
            if let Some(content) = case.get("content") {
                let range = find_dj_root_content_range(html);
                if content.is_null() {
                    assert!(
                        range.is_none(),
                        "{name}: incomplete end token accepted: {range:?}"
                    );
                } else {
                    let (start, end) = range.expect("complete end token");
                    let content = content.as_str().unwrap();
                    assert_eq!(&html[start..end], content, "{name}");
                    let (page, inner) = html5ever_children(html, content);
                    assert_eq!(
                        page, inner,
                        "{name}: html5ever reads the root's content differently"
                    );
                }
            }
        }
    }

    /// Tag soup around candidate roots, judged against html5ever: parse
    /// errors inside a tag (a `<`, a quote or a NUL in a name or an unquoted
    /// value, a tag or quoted value open at EOF), `{% %}` text, raw text and
    /// comments, stray end tags and `<body>` tags. The scanner must pick the
    /// element html5ever roots the VDOM at. Left out, as the corpus pins
    /// them: other views' containers (tree construction decides where a
    /// misnested one ends), elements the tree builder closes or moves (`<p>`,
    /// tables, lists) and the script double-escaped state.
    #[test]
    fn the_scanner_picks_html5evers_root_on_tag_soup() {
        const PIECES: &[&str] = &[
            "<",
            ">",
            "/",
            "<div",
            "<div ",
            "</div>",
            "<DIV",
            "=",
            "\"",
            "'",
            " ",
            "\n",
            "<!--",
            "-->",
            "--!>",
            "<!-->",
            "<!doctype html>",
            "<?x?>",
            "<style>",
            "</style>",
            "<textarea>",
            "</textarea>",
            "a",
            "b=c",
            "x='<div>'",
            "y=\"</div>\"",
            "<span>",
            "</span>",
            "</ div>",
            "</>",
            "</body>",
            "</section>",
            "{% if x %}",
            "{% else %}",
            "{% endif %}",
            "</div >",
            "<div/>",
            "\u{e9}",
            "&lt;",
            "<body>",
            "<html>",
            "<head>",
            "</head>",
            "</script x<y>",
            "<body dj-view #>",
            "<body dj-root #>",
            "<section dj-root #>",
            "<div dj-root #>",
            "<div dj-view #>",
            "<span dj-view #>",
            "<div a<b dj-root #>",
            "<i x=<y dj-view #>",
            "<div a\"b dj-root #>",
            "<div dj-root # t=\"",
            "<div\0 dj-root #>",
        ];
        let mut seed: u64 = 3031;
        let mut below = |n: usize| {
            seed = seed
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            ((seed >> 33) % n as u64) as usize
        };
        // The id of the candidate tag an element came from: html5ever keeps
        // the first of duplicate attributes, so read the first one too.
        let id_in = |tag: &str| {
            tag.find("data-k=")
                .map(|at| tag[at + 7..].split(['>', ' ']).next().unwrap().to_string())
        };
        for _ in 0..20_000 {
            let mut html = String::new();
            for k in 0..below(20) {
                html.push_str(&PIECES[below(PIECES.len())].replace('#', &format!("data-k={k}")));
            }
            let Ok(root) = parse_html(&html) else {
                continue;
            };
            let has = |a: &str| root.attrs.contains_key(a);
            let html5ever = if !(has("dj-root") || has("dj-view")) {
                None
            } else if root.tag == "body" {
                Some("body".to_string())
            } else {
                Some(root.attrs.get("data-k").cloned().unwrap_or_default())
            };
            let scanner = find_root_open(html.as_bytes(), true).map(|open| {
                if open.name == b"body" {
                    "body".to_string()
                } else {
                    id_in(&html[open.start..open.end]).unwrap_or_default()
                }
            });
            assert_eq!(scanner, html5ever, "{html:?}");
            if let Some(span) = find_root_span(html.as_bytes(), true) {
                assert!(span.open_start < span.open_end, "{html:?}");
                if let Some((close_start, close_end)) = span.close {
                    assert!(
                        span.open_end <= close_start && close_start < close_end,
                        "{html:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn textarea_rcdata_cannot_select_or_close_the_body_root() {
        for (open, close) in [
            ("<textarea>", "</textarea>"),
            ("<TEXTAREA data-note='>'>", "</TeXtArEa >"),
            ("<textarea/>", "</textarea>"),
        ] {
            let html = format!(
                "<body dj-root>{open}<section dj-root>fake</section></body></textareax>{close}<main>real</main></body>"
            );
            let (start, end) = find_dj_root_content_range(&html).expect("body root");
            assert_eq!(
                &html[start..end],
                &html["<body dj-root>".len()..html.len() - "</body>".len()]
            );
        }
        let html = "<body dj-root><textarea dj-root>literal <textarea> text</textarea></body>";
        let (start, end) = find_dj_root_content_range(html).expect("textarea itself is a root");
        assert_eq!(&html[start..end], "literal <textarea> text");
        let html = "<body dj-root><textarea><section dj-root>fake</section>";
        assert_eq!(
            find_root_open(html.as_bytes(), true)
                .expect("body fallback")
                .name,
            b"body"
        );
    }

    #[test]
    fn the_vdom_picks_the_corpus_root() {
        for case in corpus() {
            let name = case["name"].as_str().unwrap();
            let html = case["html"].as_str().unwrap();
            if html.is_empty() {
                continue;
            }
            let root = parse_html(html).unwrap_or_else(|e| panic!("{name}: {e}"));
            if case["root"].as_bool().unwrap_or(false) {
                assert!(
                    root.attrs.contains_key(MARK),
                    "{name}: rooted at <{}> {:?}",
                    root.tag,
                    root.attrs
                );
            } else {
                // No root: the documented fallback, the first element child of <body>.
                assert!(!root.attrs.contains_key(MARK), "{name}");
                assert_eq!(
                    root.tag,
                    case["vdom_fallback_tag"].as_str().unwrap(),
                    "{name}"
                );
            }
        }
    }

    #[test]
    fn the_scanner_range_and_the_vdom_cover_the_same_element() {
        // The text fast path pairs the scanner's byte range with the VDOM's
        // text nodes one to one; both must be about the same element.
        let html = "<nav dj-view=\"a.B\">NAV</nav><main dj-root>MAIN</main>";
        let (from, to) = find_dj_root_content_range(html).unwrap();
        assert_eq!(&html[from..to], "MAIN");
        let root = parse_html(html).unwrap();
        assert_eq!(root.tag, "main");
        assert_eq!(root.children[0].text.as_deref(), Some("MAIN"));

        let page = "<div dj-view=\"p.P\">P<div dj-view data-djust-embedded=\"c\"><div dj-root>C</div></div>Q</div>";
        let (from, to) = find_dj_root_content_range(page).unwrap();
        assert!(page[from..to].starts_with("P<div dj-view data-djust-embedded"));
        assert_eq!(
            parse_html(page).unwrap().attrs.get("dj-view").unwrap(),
            "p.P"
        );
    }

    #[test]
    fn a_page_that_is_only_embedded_children_has_no_root() {
        let html = "<p>x</p><div dj-view data-djust-embedded=\"c\"><div dj-root>C</div></div>";
        assert_eq!(find_root_open(html.as_bytes(), true), None);
        assert_eq!(find_dj_root_content_range(html), None);
    }

    #[test]
    fn many_embedded_children_scan_in_linear_time() {
        let mut html = String::from("<div dj-view=\"p.P\">");
        for i in 0..4000 {
            html.push_str(&format!(
                "<div dj-view data-djust-embedded=\"c{i}\"><div><div dj-root>c</div></div></div>"
            ));
        }
        html.push_str("</div>");
        let started = std::time::Instant::now();
        let open = find_root_open(html.as_bytes(), true).unwrap();
        assert_eq!(open.end, "<div dj-view=\"p.P\">".len());
        assert!(started.elapsed().as_secs() < 2);
    }
}

#[cfg(test)]
mod dj_root_content_range_2663 {
    //! `find_dj_root_content_range` must treat `<script>`/`<style>` bodies
    //! and HTML comments as raw text (#2663). Before the fix, a JavaScript
    //! comment reading `<div dj-root>` was found as the root (when before
    //! the real one) or counted as an open (when inside it), the walk never
    //! balanced, and the caller's `unwrap_or((0, len))` silently made the
    //! WHOLE document the root content.
    use super::find_dj_root_content_range;

    fn inner(html: &str) -> Option<&str> {
        find_dj_root_content_range(html).map(|(s, e)| &html[s..e])
    }

    #[test]
    fn end_tag_attributes_and_self_closing_flag_3054() {
        for closing in ["</main ignored='>'>", "</main/>"] {
            let html = format!("<main dj-root>real{closing}<footer>tail</footer>");
            let root = djust_vdom::parse_html(&html).unwrap();
            assert_eq!(root.tag, "main");
            assert_eq!(root.children.len(), 1);
            assert_eq!(inner(&html), Some("real"));
        }
    }

    #[test]
    fn html_whitespace_and_comment_error_recovery_3054() {
        for prefix in [
            "<script\x0c>\"<div dj-root>fake</div>\"</script>",
            "<style\x0c>\"<div dj-root>fake</div>\"</style>",
            "<div\x0bdj-root>fake</div>",
            "<div\u{00a0}dj-root>fake</div>",
            "<div a\x0bdj-root>fake</div>",
            "<div a\u{00a0}dj-root>fake</div>",
            "<!-->",
            "<!--->",
            "<!--x--!>",
        ] {
            let html = format!("{prefix}<main dj-root>real</main>");
            let root = djust_vdom::parse_html(&html).unwrap();
            assert_eq!(root.tag, "main", "{html:?}");
            assert!(root.attrs.contains_key("dj-root"));
            assert_eq!(inner(&html), Some("real"), "{html:?}");
        }
    }

    #[test]
    fn malformed_attribute_and_comment_recovery_3054() {
        // parse_html uses the production html5ever tokenizer, independently
        // checking which tag actually owns the marker after error recovery.
        for (html, tag, expected) in [
            (
                "<div a=b\"<section dj-root>\">inside</div><main dj-root>later</main>",
                "div",
                "\">inside",
            ),
            (
                "<?x \"<div dj-root>\" ?><main dj-root>real</main>",
                "main",
                "real",
            ),
            (
                "<!bogus \"<div dj-root>\"><main dj-root>real</main>",
                "main",
                "real",
            ),
        ] {
            let root = djust_vdom::parse_html(html).unwrap();
            assert_eq!(root.tag, tag);
            assert!(root.attrs.contains_key("dj-root"));
            assert_eq!(inner(html), Some(expected));
        }
    }

    #[test]
    fn unfinished_tokens_do_not_emit_roots_3054() {
        for html in [
            "<p title=\"never><main dj-root>phantom</main>",
            "<p a=never<main dj-root",
        ] {
            assert_eq!(inner(html), None);
            assert!(!djust_vdom::parse_html(html)
                .unwrap()
                .attrs
                .contains_key("dj-root"));
        }
    }

    #[test]
    fn close_walk_obeys_attribute_and_bogus_comment_states_3054() {
        for body in [
            "<p title=\"> </main> phantom\">real</p>",
            "<?bogus </main> tail?>real",
            "<!bogus </main> tail>real",
        ] {
            let html = format!("<main dj-root>{body}</main><footer>end</footer>");
            assert_eq!(inner(&html), Some(body));
            assert_eq!(djust_vdom::parse_html(&html).unwrap().tag, "main");
        }
    }

    #[test]
    fn issue_shape_script_comment_before_the_root() {
        // The djust.org `/examples/` shape: the comment precedes the real
        // root in document order, so the LOCATING scan hit it first.
        let html = "<html><head><script>\n  // base.html wraps the content block in <div dj-root>\n</script></head>\
                    <body><nav></nav><main><div dj-root><p>hello</p></div></main><footer></footer></body></html>";
        assert_eq!(inner(html), Some("<p>hello</p>"));
    }

    #[test]
    fn script_comment_after_the_root_still_balances() {
        let html = "<body><div dj-root><p>hello</p></div><footer></footer>\
                    <script>// this comment mentions <div dj-root> and that is enough</script></body>";
        assert_eq!(inner(html), Some("<p>hello</p>"));
    }

    #[test]
    fn div_open_inside_a_script_inside_the_root() {
        let html =
            "<div dj-root><script>var s = '<div class=\"x\">';</script><p>a</p></div><b>after</b>";
        assert_eq!(
            inner(html),
            Some("<script>var s = '<div class=\"x\">';</script><p>a</p>")
        );
    }

    #[test]
    fn div_close_inside_a_script_does_not_close_early() {
        let html = "<div dj-root><script>var s = '</div>';</script><p>a</p></div><b>after</b>";
        assert_eq!(
            inner(html),
            Some("<script>var s = '</div>';</script><p>a</p>")
        );
    }

    #[test]
    fn style_body_is_raw_text() {
        let html = "<div dj-root><style>/* <div> */ .x{}</style></div><b>after</b>";
        assert_eq!(inner(html), Some("<style>/* <div> */ .x{}</style>"));
    }

    #[test]
    fn html_comment_with_a_phantom_root_before_the_real_one() {
        // A comment containing `>` used to end the `<!` skip early.
        let html = "<!-- <div dj-root> --><div dj-root><p>a</p></div>";
        assert_eq!(inner(html), Some("<p>a</p>"));
    }

    #[test]
    fn script_tag_case_and_attributes() {
        let html = "<div dj-root><SCRIPT type=\"module\">// <div>\n</SCRIPT ></div><b>after</b>";
        assert_eq!(
            inner(html),
            Some("<SCRIPT type=\"module\">// <div>\n</SCRIPT >")
        );
    }

    #[test]
    fn scripted_is_not_script() {
        // `<scripted>` is an ordinary (unknown) element, not a raw-text one.
        let html = "<div dj-root><scripted><div>x</div></scripted></div><b>after</b>";
        assert_eq!(inner(html), Some("<scripted><div>x</div></scripted>"));
    }

    #[test]
    fn unterminated_script_runs_to_eof_and_returns_none() {
        let html = "<div dj-root><script>// <div dj-root>";
        assert_eq!(find_dj_root_content_range(html), None);
    }

    #[test]
    fn non_div_root_is_found_and_balanced_by_its_own_name() {
        let html =
            "<body><section dj-root><section>x</section><p>y</p></section><b>after</b></body>";
        assert_eq!(
            inner(html),
            Some("<section>x</section><p>y</p>"),
            "root may be any element (#2892)"
        );
    }

    #[test]
    fn view_prefixed_attributes_are_not_the_root_marker() {
        // `<body dj-view-transitions>` precedes the real root; a prefix match
        // selected <body> and started the text scan in the wrong place.
        let html = "<html><body dj-view-transitions><nav>N</nav>\
                    <main dj-view=\"a.B\"><p>x</p></main><div dj-viewport-top=\"t\"></div></body></html>";
        assert_eq!(inner(html), Some("<p>x</p>"));
    }

    #[test]
    fn marker_after_tab_or_newline_is_found() {
        assert_eq!(inner("<div\tdj-root><p>a</p></div>"), Some("<p>a</p>"));
        assert_eq!(
            inner("<div\ndj-view=\"a.B\"><p>a</p></div>"),
            Some("<p>a</p>")
        );
    }

    #[test]
    fn marker_inside_a_quoted_value_is_text() {
        // A user value containing ` dj-root ` must not become the root (#2981
        // review: the Python twin stamped dj-view inside such a value).
        let html = "<input value=\"x dj-root onfocus=y\"><div title='a dj-view b'>\
                    </div><main dj-root><p>r</p></main>";
        assert_eq!(inner(html), Some("<p>r</p>"));
    }

    #[test]
    fn gt_inside_a_quoted_value_does_not_end_the_tag() {
        let html = "<div title=\"a>b\" dj-root><p>r</p></div>";
        assert_eq!(inner(html), Some("<p>r</p>"));
    }

    #[test]
    fn root_on_body_is_selected_3302() {
        assert_eq!(inner("<body dj-root><p>a</p></body>"), Some("<p>a</p>"));
        assert_eq!(
            inner("<body dj-view=\"a.B\"><p>a</p></body>"),
            Some("<p>a</p>")
        );
    }

    #[test]
    fn root_on_html_or_head_is_not_selected() {
        assert_eq!(inner("<html dj-root><body><p>a</p></body></html>"), None);
        assert_eq!(
            inner("<html><head dj-view=\"a.B\"></head><body><p>a</p></body></html>"),
            None
        );
    }

    #[test]
    fn root_markup_inside_a_quoted_value_is_text_3030() {
        // The Python twin (`_mask_for_root_search`) masks the `<` inside the
        // value; both sides pick <main>. Pinned in
        // `python/djust/tests/test_root_locator_parity_3030.py`.
        let html = "<div data-h=\"<section dj-root>\"><main dj-root><p>r</p></main></div>";
        assert_eq!(inner(html), Some("<p>r</p>"));
    }

    #[test]
    fn lt_not_followed_by_a_tag_name_is_text_3030() {
        // `a < b "…"` is text: the quote does not open a value that hides the
        // real root (the HTML tokenizer's rule, and the Python walker's).
        let html = "<p>a < b \"<main dj-root><i>r</i></main>\"</p>";
        assert_eq!(inner(html), Some("<i>r</i>"));
    }

    #[test]
    fn lt_that_is_text_does_not_hide_the_close_tag_3030() {
        let html = "<main dj-root>a < b</main><b>after</b>";
        assert_eq!(inner(html), Some("a < b"));
    }
}

#[cfg(test)]
mod panic_boundary_tests {
    //! The empirical half of #2343: `guard_panic` really does convert an
    //! unwind into a containable Python exception, and PyO3's own conversion
    //! really does not.
    //!
    //! The Python-side companion (`python/tests/test_panic_boundary_2343.py`)
    //! cannot check the second claim: `pyo3_runtime.PanicException` is created
    //! lazily by PyO3 on the FIRST panic, and after this fix there is no
    //! reachable panic left for it to be created by — which is the point, but
    //! it means the premise has to be falsified from Rust, where the type is
    //! nameable without one.
    //!
    //! Run with `cargo test -p djust_live --no-default-features` (the
    //! `extension-module` feature drops libpython at link time; see the
    //! `[features]` note in this crate's Cargo.toml).
    use super::guard_panic;
    use pyo3::exceptions::PyException;
    use pyo3::panic::PanicException;
    use pyo3::prelude::*;
    use pyo3::types::PyType;

    #[test]
    fn pyo3s_panic_exception_is_not_an_exception() {
        // The whole reason the boundary exists. If this ever goes red, PyO3
        // reparented `PanicException` and `except Exception` in
        // `LiveViewConsumer.receive` would contain a panic unaided.
        Python::initialize();
        Python::attach(|py| {
            let panic_ty: Bound<'_, PyType> = py.get_type::<PanicException>();
            let exception_ty: Bound<'_, PyType> = py.get_type::<PyException>();
            assert!(
                !panic_ty.is_subclass(&exception_ty).unwrap(),
                "PanicException now derives from Exception"
            );
        });
    }

    #[test]
    fn guard_panic_converts_an_unwind_into_a_containable_exception() {
        Python::initialize();
        Python::attach(|py| {
            // The default hook would print this panic's file:line to stderr
            // during the test run; silence it so a PASSING test does not look
            // like a crash in the log.
            let previous = std::panic::take_hook();
            std::panic::set_hook(Box::new(|_| {}));
            let result: PyResult<()> =
                guard_panic("probe_entry", || panic!("deliberate probe panic"));
            std::panic::set_hook(previous);

            let err = result.expect_err("the panic should have become an Err");
            let exception_ty: Bound<'_, PyType> = py.get_type::<PyException>();
            assert!(
                err.get_type(py).is_subclass(&exception_ty).unwrap(),
                "guard_panic produced a type that is not an Exception"
            );
            let message = err.value(py).to_string();
            // The entry-point label and the payload are the only diagnostics a
            // caught panic carries, so both are part of the contract.
            assert!(message.contains("probe_entry"), "message: {message}");
            assert!(
                message.contains("deliberate probe panic"),
                "message: {message}"
            );
        });
    }

    #[test]
    fn guard_panic_is_transparent_when_nothing_panics() {
        Python::initialize();
        let ok = guard_panic("probe_entry", || Ok(7u8)).unwrap();
        assert_eq!(ok, 7);
        // An ordinary Err passes through as itself rather than being
        // re-wrapped as an internal error -- a template that fails to render
        // must keep saying so.
        let err = guard_panic("probe_entry", || -> PyResult<u8> {
            Err(pyo3::exceptions::PyValueError::new_err("ordinary failure"))
        })
        .unwrap_err();
        Python::attach(|py| {
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            assert!(err.value(py).to_string().contains("ordinary failure"));
        });
    }
}

#[cfg(test)]
mod fast_path_flag_tests {
    //! Pins `RenderTiming::fast_path` (#2532) so the model-backed benchmark's
    //! "was the text fast path taken?" assertion rests on an instrument that is
    //! itself tested, not inferred from `diff_ms == 0.0`.
    //!
    //! Run with `cargo test -p djust_live --no-default-features` (see the
    //! `[features]` note in this crate's Cargo.toml).
    use super::{RustLiveViewBackend, FAST_PATH_FRAGMENT, FAST_PATH_NONE, FAST_PATH_TEXT_REGION};
    use djust_core::{ObjectKey, Value};
    use indexmap::IndexMap;
    use pyo3::prelude::*;
    use std::collections::HashMap;

    const TEMPLATE: &str = concat!(
        "<div dj-id=\"0\"><p>{{ label }}</p>",
        "<table><tbody>{% for row in rows %}",
        "<tr class=\"{% if row.id == highlight_id %}hl{% endif %}\">",
        "<td>{{ row.title }}</td><td>{{ row.views }}</td></tr>",
        "{% endfor %}</tbody></table></div>"
    );

    fn row(id: i64, views: i64) -> Value {
        let mut m = IndexMap::new();
        m.insert(ObjectKey::Str("id".to_string()), Value::Integer(id));
        m.insert(
            ObjectKey::Str("title".to_string()),
            Value::String(format!("Post {id}")),
        );
        m.insert(ObjectKey::Str("views".to_string()), Value::Integer(views));
        Value::Object(Box::new(m))
    }

    fn state(label: &str, highlight_id: i64, views7: i64) -> HashMap<String, Value> {
        let mut s = HashMap::new();
        s.insert("label".to_string(), Value::String(label.to_string()));
        s.insert("highlight_id".to_string(), Value::Integer(highlight_id));
        s.insert(
            "rows".to_string(),
            Value::List(
                (1..=10)
                    .map(|i| row(i, if i == 7 { views7 } else { 100 + i }))
                    .collect(),
            ),
        );
        s
    }

    fn timing(view: &RustLiveViewBackend, key: &str) -> f64 {
        view.get_render_timing()
            .and_then(|m| m.get(key).copied())
            .expect("render_with_diff stores a timing dict")
    }

    fn mounted() -> RustLiveViewBackend {
        Python::initialize();
        let mut view = RustLiveViewBackend::new_rust(TEMPLATE.to_string());
        view.update_state_rust(state("v0", 0, 107));
        view.render_with_diff_detached().expect("initial render");
        view
    }

    #[test]
    fn first_render_reports_no_fast_path() {
        let view = mounted();
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_NONE);
    }

    #[test]
    fn text_only_change_outside_the_loop_takes_the_fragment_fast_path() {
        let mut view = mounted();
        view.update_state_rust(state("v1", 0, 107));
        view.set_changed_keys(vec!["label".to_string()]);
        let (_html, patches, _v) = view.render_with_diff_detached().expect("re-render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_FRAGMENT);
        // The flag agrees with the pre-#2532 inference the benchmark cross-checks.
        assert_eq!(timing(&view, "diff_ms"), 0.0);
        let patches = patches.expect("a diff render returns patches");
        assert!(patches.contains("SetText"), "patches: {patches}");
        assert!(!patches.contains("SetAttr"), "patches: {patches}");
    }

    #[test]
    fn identical_template_source_keeps_the_text_region_fast_path() {
        let mut view = mounted();
        view.update_template(TEMPLATE.to_string());
        view.update_state_rust(state("v1", 0, 107));
        view.set_changed_keys(vec!["label".to_string()]);
        let (html, patches, _version) = view.render_with_diff_detached().expect("re-render");
        assert!(html.contains("v1"));
        assert!(patches.expect("patches").contains("SetText"));
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_TEXT_REGION);
    }

    #[test]
    fn changed_template_source_still_invalidates_the_render_cache() {
        let mut view = mounted();
        let changed = TEMPLATE.replace("<p>{{ label }}</p>", "<strong>{{ label }}</strong>");
        view.update_template(changed);
        view.update_state_rust(state("new", 0, 107));
        view.set_changed_keys(vec!["label".to_string()]);
        let (html, patches, _version) = view.render_with_diff_detached().expect("re-render");
        assert!(html.contains("<strong"), "{html}");
        assert!(html.contains("new"), "{html}");
        assert!(!html.contains("<p>v0</p>"), "{html}");
        assert!(patches.is_some());
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_NONE);
    }

    // #2898: fragments and the HTML byte diff are RAW html; a SetText carries
    // the decoded text the client assigns to `textContent`.
    #[test]
    fn fragment_fast_path_sends_decoded_text() {
        let mut view = mounted();
        view.update_state_rust(state("a & <b>", 0, 107));
        view.set_changed_keys(vec!["label".to_string()]);
        let (html, patches, _v) = view.render_with_diff_detached().expect("re-render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_FRAGMENT);
        let patches = patches.expect("patches");
        assert!(
            patches.contains(r#""text":"a & <b>""#),
            "patches: {patches}"
        );
        assert!(html.contains("a &amp; &lt;b&gt;</p>"), "html: {html}");
    }

    fn one_var_view(template: &str, x: &str) -> RustLiveViewBackend {
        Python::initialize();
        let mut view = RustLiveViewBackend::new_rust(template.to_string());
        let mut s = HashMap::new();
        s.insert("x".to_string(), Value::String(x.to_string()));
        view.update_state_rust(s);
        view.render_with_diff_detached().expect("initial render");
        view
    }

    fn set_x(view: &mut RustLiveViewBackend, x: &str) -> String {
        let mut s = HashMap::new();
        s.insert("x".to_string(), Value::String(x.to_string()));
        view.update_state_rust(s);
        view.set_changed_keys(vec!["x".to_string()]);
        let (_html, patches, _v) = view.render_with_diff_detached().expect("re-render");
        patches.expect("patches")
    }

    #[test]
    fn text_region_fast_path_sends_decoded_text() {
        // The first value holds no entity, so the old raw text equals the
        // VDOM text and the old offset check alone could not catch it.
        let tpl = r#"<div dj-id="0"><p>{{ x|safe }}</p></div>"#;
        let mut view = one_var_view(tpl, "<b>overview</b>");
        let patches = set_x(&mut view, "<b>a &amp; b</b>");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_TEXT_REGION);
        assert!(patches.contains(r#""text":"a & b""#), "patches: {patches}");
        let patches = set_x(&mut view, "<b>&lt;script&gt; &#233;</b>");
        assert!(
            patches.contains("\"text\":\"<script> \u{e9}\""),
            "patches: {patches}"
        );
    }

    #[test]
    fn undecodable_entity_falls_back_to_the_full_parse() {
        let tpl = r#"<div dj-id="0"><p>{{ x|safe }}</p></div>"#;
        let mut view = one_var_view(tpl, "<b>overview</b>");
        let patches = set_x(&mut view, "<b>a&nbsp;b</b>");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_NONE);
        assert!(patches.contains("a\u{a0}b"), "patches: {patches}");
    }

    #[test]
    fn script_body_is_not_decoded() {
        let tpl = r#"<div dj-id="0"><script>var s = "{{ x|safe }}";</script></div>"#;
        let mut view = one_var_view(tpl, "one");
        let patches = set_x(&mut view, "a &amp; b");
        assert!(
            patches.contains(r#"var s = \"a &amp; b\";"#),
            "patches: {patches}"
        );
    }

    #[test]
    fn raw_text_elements_are_not_decoded_and_foreign_ones_fall_back() {
        // html5ever keeps these bodies verbatim (noscript: scripting is on).
        for tag in ["noscript", "xmp", "iframe", "noembed", "noframes"] {
            let tpl = format!(r#"<div dj-id="0"><{tag}>{{{{ x|safe }}}}</{tag}></div>"#);
            let mut view = one_var_view(&tpl, "Enable JS");
            let patches = set_x(&mut view, "Tom &amp; Jerry");
            assert!(
                patches.contains(r#""text":"Tom &amp; Jerry""#),
                "{tag}: {patches}"
            );
        }
        // Inside svg/math, style/script are foreign elements whose text IS
        // decoded — the fast path must not guess: full parse.
        for tpl in [
            r#"<div dj-id="0"><svg><style>{{ x|safe }}</style></svg></div>"#,
            r#"<div dj-id="0"><svg><script>{{ x|safe }}</script></svg></div>"#,
        ] {
            let mut view = one_var_view(tpl, "Enable JS");
            let patches = set_x(&mut view, "Tom &amp; Jerry");
            assert_eq!(timing(&view, "fast_path"), FAST_PATH_NONE, "{tpl}");
            assert!(
                patches.contains(r#""text":"Tom & Jerry""#),
                "{tpl}: {patches}"
            );
        }
    }

    #[test]
    fn text_fast_paths_fall_back_when_text_is_foster_parented() {
        // Text directly in a <table> is moved before the table, so the VDOM's
        // text order differs from the source's. With equal texts the count
        // and content checks both passed and the change went to the moved
        // node instead of the cell. Fragment path ({{ x }}) and text-region
        // path ({{ x|safe }} holding a tag).
        for (tpl, first, second) in [
            (
                r#"<div dj-id="0"><table><tr><td>{{ x }}</td></tr>same</table></div>"#,
                "same",
                "W",
            ),
            (
                r#"<div dj-id="0"><table><tr><td>{{ x|safe }}</td></tr>same</table></div>"#,
                "<i>same</i>",
                "<i>W</i>",
            ),
        ] {
            let mut view = one_var_view(tpl, first);
            let patches = set_x(&mut view, second);
            assert!(patches.contains(r#""text":"W""#), "{patches}");
            assert!(!patches.contains(r#""path":[0]"#), "{patches}");
        }

        fn parents(html: &str) -> Option<Vec<Option<&str>>> {
            super::scan_html_text_runs(html)
                .map(|runs| runs.iter().map(|&(_, _, open)| open).collect())
        }
        assert_eq!(
            parents("<table><tr><td>a</td></tr>b</table>"),
            Some(vec![Some("td"), Some("table")])
        );
        assert_eq!(
            parents("<p>a<style>b</style></p>c"),
            Some(vec![Some("p"), Some("style"), None])
        );
        // A start tag that would be foster-parented gives no runs at all.
        assert_eq!(parents("<table><tr><td>a</td></tr><b>a</b></table>"), None);
    }

    #[test]
    fn text_index_is_not_built_over_foreign_style_or_script() {
        // In `<svg><style>` the `<g>` tags are elements: the scanner's one raw
        // run there is three VDOM text nodes. The textarea's `<b>` is the
        // opposite miscount, so the totals matched and the text change in the
        // textarea was sent to the first `<g>`.
        let tpl = concat!(
            r#"<div dj-id="0"><textarea>a<b>{{ x|safe }}</textarea>"#,
            r#"<svg><style><g>Q</g><g>y</g></style></svg></div>"#
        );
        let mut view = one_var_view(tpl, "Q");
        let patches = set_x(&mut view, "W");
        assert!(patches.contains(r#""text":"a<b>W""#), "{patches}");
        assert!(!patches.contains(r#""text":"W""#), "{patches}");

        let runs = |html: &str| super::scan_html_text_runs(html).map(|r| r.len());
        assert_eq!(runs("<svg><style>x</style></svg>"), None);
        assert_eq!(runs("<math\n><mi><script>x</script></mi></math>"), None);
        // After any svg/math start tag, closed or self-closing, too: whether
        // foreign content is still open is not decided from end tags.
        assert_eq!(runs("<svg></svg><style>x</style>"), None);
        assert_eq!(runs("<SVG/><p>a</p><script>x</script>"), None);
        // Before one, and for names that only start like it, raw text.
        assert_eq!(runs("<style>x</style><svg></svg>"), Some(1));
        assert_eq!(
            runs("<svgx></svgx><mathy></mathy><style>x</style>"),
            Some(1)
        );
    }

    #[test]
    fn foreign_content_left_open_by_an_ignored_end_tag_is_not_scanned() {
        // The tree builder ignores these `</svg>` / `</math>` tags, so the
        // `<style>` is still SVG and its `<g>` tags are elements. Counting
        // the end tags closed foreign content early, the scanner took the
        // style body as one raw run, and with the textarea's `<b>` as the
        // opposite miscount the text change went to the first `<g>`.
        // Each must give the patches a full parse gives.
        let tail = "<style><g>Q</g><g>y</g></style></svg></div>";
        for middle in [
            "<svg></math>",
            "<svg><foreignObject><div></svg></div></foreignObject>",
            "<svg><desc><p></svg></p></desc>",
        ] {
            let tpl = format!(
                r#"<div dj-id="0"><textarea>a<b>{{{{ x|safe }}}}</textarea>{middle}{tail}"#
            );
            let mut view = one_var_view(&tpl, "Q");
            let patches = set_x(&mut view, "W");

            let mut full = one_var_view(&tpl, "Q");
            full.clear_fragment_cache();
            let expected = set_x(&mut full, "W");
            assert_eq!(timing(&full, "fast_path"), FAST_PATH_NONE);
            assert_eq!(patches, expected, "{middle}");
            assert!(patches.contains(r#""text":"a<b>W""#), "{patches}");
            assert!(!patches.contains(r#""text":"W""#), "{patches}");
        }
    }

    #[test]
    fn a_sleeping_view_goes_on_as_one_that_stayed_awake() {
        let rows: String = (0..60)
            .map(|i| format!("<li id=\"r{i}\" class=\"row\">row {i} &amp; more</li>"))
            .collect();
        let tpl = format!(
            r#"<div dj-id="0"><p>{{{{ x }}}}</p><textarea>{{{{ x }}}}</textarea><ul>{rows}</ul><svg><style>a</style></svg></div>"#
        );
        let mut awake = one_var_view(&tpl, "one");
        let mut slept = one_var_view(&tpl, "one");
        let before = slept.retained_bytes()["total"];
        let version = slept.version;
        assert!(Python::attach(|py| slept.sleep(py, 1)));
        assert!(slept.sleeping());
        assert!(slept.idle_seconds().is_none());
        assert!(slept.retained_bytes()["total"] * 5 < before);
        // Asking for the page does not wake it.
        let html = Python::attach(|py| slept.committed_html(py, version).unwrap());
        assert_eq!(
            html,
            Python::attach(|py| awake.committed_html(py, version).unwrap())
        );
        assert!(slept.sleeping());

        for value in ["two", "a <b> & c", "two"] {
            let _ = Python::attach(|py| slept.sleep(py, 1));
            assert_eq!(set_x(&mut slept, value), set_x(&mut awake, value));
            assert!(!slept.sleeping());
            assert_eq!(slept.last_vdom, awake.last_vdom);
            assert_eq!(slept.version, awake.version);
        }
    }

    #[test]
    fn a_small_page_is_asked_once_whether_it_can_sleep() {
        let mut view = one_var_view(r#"<div dj-id="0"><p>{{ x }}</p></div>"#, "one");
        assert_eq!(view.idle_seconds(), Some(0.0));
        assert!(view.idle_seconds().is_some());
        assert!(!Python::attach(|py| view.sleep(py, 1 << 20)));
        assert!(view.last_vdom.is_some());
        assert!(view.idle_seconds().is_none());
        // Until it renders something else.
        let _ = set_x(&mut view, "two");
        assert_eq!(view.idle_seconds(), Some(0.0));
    }

    #[test]
    fn a_supplied_render_is_diffed_against_the_view_s_own_page() {
        let tpl = r#"<div dj-id="0"><p>{{ x }}</p><b>{{ y }}</b></div>"#;
        let mut leader = one_var_view(tpl, "one");
        let mut follower = one_var_view(tpl, "other");
        let _ = set_x(&mut leader, "two");

        follower.supplied_render = leader.shared_render();
        let (html, patches, _) = follower.render_with_diff_detached().unwrap();
        assert!(html.contains("two"), "{html}");
        assert!(patches.unwrap().contains(r#""text":"two""#));

        // Used once. The follower's own value is still "other", and with the
        // whole of its state sent again its next render shows it.
        follower.forget_fragments();
        let patches = set_x(&mut follower, "other");
        assert!(patches.contains(r#""text":"other""#), "{patches}");
        assert!(follower.supplied_render.is_none());
    }

    #[test]
    fn decode_text_entities_matches_the_parser_or_refuses() {
        let d = |s: &str| super::decode_text_entities(s).map(|c| c.into_owned());
        assert_eq!(d("plain").as_deref(), Some("plain"));
        assert_eq!(
            d("&amp;&lt;&gt;&quot;&#x27;&#39;&apos;").as_deref(),
            Some("&<>\"'''")
        );
        assert_eq!(
            d("caf&#233; &#x2014; &#X41;").as_deref(),
            Some("caf\u{e9} \u{2014} A")
        );
        // Refused: anything the fast path can't decode exactly as html5ever.
        for s in [
            "&nbsp;",
            "&amp",
            "a & b",
            "&#0;",
            "&#x80;",
            "&#xD800;",
            "&#;",
            "&#x;",
            "&#12345678;",
        ] {
            assert_eq!(d(s), None, "{s:?}");
        }
    }

    // #3013: the fragment text map is built lazily, by the text fast path,
    // not after every full parse.
    #[test]
    fn full_parse_renders_do_not_build_the_fragment_text_map() {
        let mut view = mounted();
        assert!(
            view.fragment_text_map.is_none(),
            "first render builds no map"
        );
        for h in [7, 3, 5] {
            view.update_state_rust(state("v0", h, 107));
            view.set_changed_keys(vec!["highlight_id".to_string()]);
            view.render_with_diff_detached().expect("re-render");
            assert_eq!(timing(&view, "fast_path"), FAST_PATH_NONE);
            assert!(
                view.fragment_text_map.is_none(),
                "a full parse leaves no map"
            );
        }
    }

    #[test]
    fn fragment_fast_path_builds_the_map_on_demand_and_keeps_it() {
        let mut view = mounted();
        view.update_state_rust(state("v1", 0, 107));
        view.set_changed_keys(vec!["label".to_string()]);
        let (html1, patches, _v) = view.render_with_diff_detached().expect("re-render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_FRAGMENT);
        assert!(patches.expect("patches").contains("SetText"));
        assert!(html1.contains("v1"));
        assert!(
            view.fragment_text_map.is_some(),
            "the fast path built the map"
        );

        // A second text change reuses it and still patches the right node.
        view.update_state_rust(state("v2", 0, 107));
        view.set_changed_keys(vec!["label".to_string()]);
        let (_html, patches, _v) = view.render_with_diff_detached().expect("re-render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_FRAGMENT);
        let patches = patches.expect("patches");
        assert!(patches.contains("\"v2\""), "patches: {patches}");
    }

    #[test]
    fn fast_path_after_a_full_parse_matches_the_new_tree() {
        // Full parse (attribute change), then a text change: the lazily built
        // map is built against the post-full-parse tree, so the SetText path
        // is the same one a full diff would produce.
        let mut view = mounted();
        view.update_state_rust(state("v0", 7, 107));
        view.set_changed_keys(vec!["highlight_id".to_string()]);
        view.render_with_diff_detached().expect("full parse");
        view.update_state_rust(state("v9", 7, 107));
        view.set_changed_keys(vec!["label".to_string()]);
        let (_html, fast, _v) = view.render_with_diff_detached().expect("fast path");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_FRAGMENT);

        let mut slow = mounted();
        slow.update_state_rust(state("v0", 7, 107));
        slow.set_changed_keys(vec!["highlight_id".to_string()]);
        slow.render_with_diff_detached().expect("full parse");
        slow.update_state_rust(state("v9", 7, 107));
        slow.set_changed_keys(vec!["label".to_string(), "highlight_id".to_string()]);
        slow.fragment_text_map = None;
        slow.node_html_cache = Vec::new(); // force a full render + diff
        let (_html, full, _v) = slow.render_with_diff_detached().expect("full diff");
        let (fast, full) = (fast.expect("patches"), full.expect("patches"));
        let path_of = |p: &str| -> String {
            let v: serde_json::Value = serde_json::from_str(p).expect("json patches");
            v.as_array()
                .and_then(|a| a.iter().find(|x| x["type"] == "SetText"))
                .map(|x| x["path"].to_string())
                .unwrap_or_default()
        };
        assert!(!path_of(&fast).is_empty(), "fast: {fast}");
        assert_eq!(path_of(&fast), path_of(&full), "fast: {fast} full: {full}");
    }

    /// ``["label"]`` without the conversion spellings the provenance inventory
    /// pins (`crates/djust_templates/tests/fixtures/provenance_flatten_sites.txt`
    /// lists every such line of this file): this is a test fixture, not a flatten site.
    fn label_changed() -> Vec<String> {
        ["label"].iter().copied().map(String::from).collect()
    }

    /// `static_render` (#3626): `release_baseline` drops EVERY structure the last
    /// render built from the tree, not only the tree. The cached HTML and the
    /// per-node cache are each about the size of the page, and the two indexes
    /// are built from the tree; none of them is in the serialized snapshot, so
    /// only this test sees them go.
    #[test]
    fn release_baseline_drops_the_tree_and_every_cache_built_from_it() {
        let mut view = mounted();
        view.update_state_rust(state("v1", 0, 107));
        view.set_changed_keys(label_changed());
        view.render_with_diff_detached().expect("fast path");
        view.set_changed_keys(label_changed());
        // Premises: the render left each of them behind, or the asserts below
        // would pass on a view that never had them.
        assert!(view.last_vdom.is_some(), "premise: the tree");
        assert!(view.last_root_ns.is_some(), "premise: the root namespace");
        assert!(view.last_html.is_some(), "premise: the cached HTML");
        assert!(!view.node_html_cache.is_empty(), "premise: the node cache");
        assert!(
            view.changed_keys.is_some(),
            "premise: a pending changed set"
        );
        assert!(
            view.fragment_text_map.is_some(),
            "premise: the fragment map"
        );
        assert!(view.text_node_index.is_some(), "premise: the text index");
        let version = view.version;

        view.release_baseline();

        assert!(view.last_vdom.is_none(), "the tree");
        assert!(view.last_root_ns.is_none(), "the root namespace");
        assert!(view.last_html.is_none(), "the cached HTML");
        assert!(view.node_html_cache.is_empty(), "the node cache");
        assert!(view.changed_keys.is_none(), "the pending changed set");
        assert!(view.fragment_text_map.is_none(), "the fragment map");
        assert!(view.text_node_index.is_none(), "the text index");
        assert_eq!(view.version, version, "the version counter is kept");

        // Nothing to diff against: the next render is full and keeps counting.
        view.update_state_rust(state("v2", 0, 107));
        let (html, patches, next) = view.render_with_diff_detached().expect("re-render");
        assert!(html.contains("v2"), "html: {html}");
        assert!(patches.is_none(), "a released view has no tree to diff");
        assert_eq!(next, version + 1);
    }

    #[test]
    fn attribute_change_takes_the_full_parse_and_diff() {
        let mut view = mounted();
        view.update_state_rust(state("v0", 7, 107));
        view.set_changed_keys(vec!["highlight_id".to_string()]);
        let (_html, patches, _v) = view.render_with_diff_detached().expect("re-render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_NONE);
        let patches = patches.expect("a diff render returns patches");
        assert!(patches.contains("SetAttr"), "patches: {patches}");
    }

    #[test]
    fn text_change_inside_the_loop_takes_the_text_region_fast_path() {
        // The changed fragment is the whole `{% for %}` body (it contains
        // tags), so the fragment path cannot fire; the byte diff of the full
        // HTML is still one text span inside one `<td>`.
        let mut view = mounted();
        view.update_state_rust(state("v0", 0, 108));
        view.set_changed_keys(vec!["rows".to_string()]);
        let (_html, patches, _v) = view.render_with_diff_detached().expect("re-render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_TEXT_REGION);
        assert_eq!(timing(&view, "diff_ms"), 0.0);
        let patches = patches.expect("a diff render returns patches");
        assert!(patches.contains("SetText"), "patches: {patches}");
    }

    #[test]
    fn text_changes_in_two_nodes_take_the_multi_region_fast_path() {
        // #4325: the label and one loop cell change in the same render. The
        // byte diff is two text spans with markup between them, so the
        // single-span path declines and the multi-span path patches both.
        let mut view = mounted();
        view.update_state_rust(state("v1", 0, 1080));
        view.set_changed_keys(vec!["label".to_string(), "rows".to_string()]);
        let (html, patches, _v) = view.render_with_diff_detached().expect("re-render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_TEXT_REGION);
        let patches: Vec<djust_vdom::Patch> =
            serde_json::from_str(&patches.expect("patches")).expect("patch json");
        let texts: Vec<&str> = patches
            .iter()
            .filter_map(|p| match p {
                djust_vdom::Patch::SetText { text, .. } => Some(text.as_str()),
                _ => None,
            })
            .collect();
        assert_eq!(texts, ["v1", "1080"], "patches: {patches:?}");
        assert!(html.contains(">1080</td>"), "html: {html}");

        // #4001: each SetText carries the parent's dj-id and its index, the
        // same as a full diff of the same change would emit.
        let mut slow = mounted();
        slow.update_state_rust(state("v1", 0, 1080));
        slow.set_changed_keys(vec!["label".to_string(), "rows".to_string()]);
        slow.fragment_text_map = None;
        slow.node_html_cache = Vec::new(); // force a full render + diff
        let (_html, full, _v) = slow.render_with_diff_detached().expect("full diff");
        let full: Vec<djust_vdom::Patch> =
            serde_json::from_str(&full.expect("patches")).expect("patch json");
        let hints = |ps: &[djust_vdom::Patch]| -> Vec<(Vec<usize>, Option<String>, Option<usize>)> {
            ps.iter()
                .filter_map(|p| match p {
                    djust_vdom::Patch::SetText {
                        path,
                        parent_d,
                        index,
                        ..
                    } => Some((path.clone(), parent_d.clone(), *index)),
                    _ => None,
                })
                .collect()
        };
        assert!(
            hints(&patches)
                .iter()
                .any(|h| h.1.is_some() && h.2.is_some()),
            "patches: {patches:?}"
        );
        assert_eq!(
            hints(&patches),
            hints(&full),
            "fast: {patches:?} full: {full:?}"
        );

        // The shifted index still serves the next render.
        view.update_state_rust(state("v22", 0, 7));
        view.set_changed_keys(vec!["label".to_string(), "rows".to_string()]);
        view.render_with_diff_detached().expect("re-render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_TEXT_REGION);
    }

    // ------------------------------------------------------------------
    // The second site that sets `fast_path`: `render_binary_diff` (#1104 —
    // two sites, two sets of tests). Its only text fast path is
    // `try_text_only_vdom_update_inplace`, the whole-HTML byte diff, so it
    // reports `FAST_PATH_TEXT_REGION` for EVERY text-only change — including
    // the outside-the-loop label change `render_with_diff` reports as
    // `FAST_PATH_FRAGMENT`. The first cut labelled it as the fragment path.
    // ------------------------------------------------------------------

    /// Drive the binary entry point; returns the hydrated HTML and the
    /// msgpack patches (`None` is the in-place path's documented no-patch
    /// result — see the #1970 comment at the call site).
    fn render_binary(view: &mut RustLiveViewBackend) -> (String, Option<Vec<djust_vdom::Patch>>) {
        Python::attach(|py| {
            let (html, patches, _v) = view.render_binary_diff(py).expect("binary render");
            let decoded = patches.map(|p| {
                let bytes = p
                    .bind(py)
                    .cast::<pyo3::types::PyBytes>()
                    .expect("patches are bytes")
                    .as_bytes()
                    .to_vec();
                rmp_serde::from_slice::<Vec<djust_vdom::Patch>>(&bytes).expect("msgpack patches")
            });
            (html, decoded)
        })
    }

    fn mounted_binary() -> RustLiveViewBackend {
        Python::initialize();
        let mut view = RustLiveViewBackend::new_rust(TEMPLATE.to_string());
        view.update_state_rust(state("v0", 0, 107));
        render_binary(&mut view);
        view
    }

    #[test]
    fn binary_first_render_reports_no_fast_path() {
        let view = mounted_binary();
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_NONE);
    }

    #[test]
    fn binary_text_only_change_outside_the_loop_is_the_text_region_path_not_fragment() {
        // The same label change that takes the FRAGMENT path through
        // `render_with_diff`: the binary path has no changed-fragment list,
        // so it can only have reached the patched VDOM via the whole-HTML
        // byte diff — the region mechanism.
        let mut view = mounted_binary();
        view.update_state_rust(state("v1", 0, 107));
        view.set_changed_keys(vec!["label".to_string()]);
        let (html, patches) = render_binary(&mut view);
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_TEXT_REGION);
        assert_ne!(timing(&view, "fast_path"), FAST_PATH_FRAGMENT);
        assert!(html.contains(">v1</p>"), "html: {html}");
        // The in-place path patches the old tree and emits no patch list.
        assert!(patches.is_none(), "patches: {patches:?}");
    }

    #[test]
    fn binary_text_change_inside_the_loop_takes_the_text_region_fast_path() {
        let mut view = mounted_binary();
        view.update_state_rust(state("v0", 0, 108));
        view.set_changed_keys(vec!["rows".to_string()]);
        let (html, patches) = render_binary(&mut view);
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_TEXT_REGION);
        assert!(html.contains(">108</td>"), "html: {html}");
        assert!(patches.is_none(), "patches: {patches:?}");
    }

    #[test]
    fn binary_attribute_change_takes_the_full_parse_and_diff() {
        let mut view = mounted_binary();
        view.update_state_rust(state("v0", 7, 107));
        view.set_changed_keys(vec!["highlight_id".to_string()]);
        let (_html, patches) = render_binary(&mut view);
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_NONE);
        let patches = patches.expect("a structural change returns patches");
        assert!(
            patches
                .iter()
                .any(|p| matches!(p, djust_vdom::Patch::SetAttr { .. })),
            "patches: {patches:?}"
        );
    }
}

#[cfg(test)]
mod text_region_in_place_4325 {
    //! #4325 C1: the text-region fast paths decide against the borrowed tree
    //! and the caller applies their plan to `last_vdom` in place, instead of
    //! patching a clone. Output-identical by construction; these pin it.
    use super::{
        apply_text_region_edits, build_text_node_index, try_multi_text_region_fast_path,
        try_text_region_fast_path, RustLiveViewBackend, TextNodeEntry, TextRegionEdit,
        FAST_PATH_NONE, FAST_PATH_TEXT_REGION,
    };
    use djust_core::{ObjectKey, Value};
    use indexmap::IndexMap;
    use pyo3::prelude::*;
    use std::collections::HashMap;

    const TEMPLATE: &str = concat!(
        "<div dj-root><p>{{ label }}</p>",
        "<table>{% for row in rows %}<tr><td>{{ row.a }}</td><td>{{ row.b }}</td></tr>",
        "{% endfor %}</table></div>"
    );

    fn state(label: &str, cells: &[(&str, &str)]) -> HashMap<String, Value> {
        let rows = cells
            .iter()
            .map(|(a, b)| {
                let mut m = IndexMap::new();
                m.insert(ObjectKey::Str(own("a")), Value::String(own(a)));
                m.insert(ObjectKey::Str(own("b")), Value::String(own(b)));
                Value::Object(Box::new(m))
            })
            .collect();
        let mut s = HashMap::new();
        s.insert(own("label"), Value::String(own(label)));
        s.insert(own("rows"), Value::List(rows));
        s
    }

    /// An owned copy, spelled so the provenance inventory (which pins the
    /// usual conversion spellings) does not read test fixtures as sites.
    fn own(s: &str) -> String {
        s.chars().collect()
    }

    /// An index entry's byte range and path.
    fn span(e: &TextNodeEntry) -> (usize, usize, Vec<usize>) {
        (e.html_start, e.html_end, e.path())
    }

    const BASE: [(&str, &str); 4] = [("a0", "b0"), ("a1", "b1"), ("a2", "b2"), ("a3", "b3")];

    fn timing(view: &RustLiveViewBackend, key: &str) -> f64 {
        view.get_render_timing()
            .and_then(|m| m.get(key).copied())
            .expect("timing")
    }

    fn mounted() -> RustLiveViewBackend {
        Python::initialize();
        let mut view = RustLiveViewBackend::new_rust(own(TEMPLATE));
        view.update_state_rust(state("L", &BASE));
        view.render_with_diff_detached().expect("initial render");
        view
    }

    /// Render `next` on a fresh view with every fast path off: the full
    /// parse and diff the in-place result must equal.
    fn full_parse(next: &HashMap<String, Value>) -> (String, serde_json::Value, String) {
        let mut slow = mounted();
        slow.update_state_rust(next.clone());
        slow.set_changed_keys(vec![own("label"), own("rows")]);
        slow.fragment_text_map = None;
        slow.node_html_cache = Vec::new();
        slow.text_node_index = None;
        let (html, patches, _) = slow.render_with_diff_detached().expect("full diff");
        assert_eq!(timing(&slow, "fast_path"), FAST_PATH_NONE);
        let tree = slow.last_vdom.as_ref().expect("tree").to_html();
        (
            html,
            serde_json::from_str(&patches.expect("patches")).expect("json"),
            tree,
        )
    }

    fn fast(next: &HashMap<String, Value>) -> (String, serde_json::Value, String) {
        let mut view = mounted();
        view.update_state_rust(next.clone());
        view.set_changed_keys(vec![own("rows")]);
        let (html, patches, _) = view.render_with_diff_detached().expect("render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_TEXT_REGION);
        let tree = view.last_vdom.as_ref().expect("tree").to_html();
        // The index the path shifted still describes the patched tree.
        let rebuilt = build_text_node_index(
            view.last_html.as_deref().expect("html"),
            view.last_vdom.as_ref().expect("tree"),
        );
        let kept = view.text_node_index.as_ref().expect("index");
        assert_eq!(kept.len(), rebuilt.len());
        for (k, r) in kept.iter().zip(&rebuilt) {
            assert_eq!(span(k), span(r));
        }
        (
            html,
            serde_json::from_str(&patches.expect("patches")).expect("json"),
            tree,
        )
    }

    #[test]
    fn single_span_in_place_equals_the_full_parse() {
        let mut cells = BASE;
        cells[2].1 = "b2-longer";
        let next = state("L", &cells);
        assert_eq!(fast(&next), full_parse(&next));
    }

    #[test]
    fn several_spans_in_place_equal_the_full_parse() {
        let mut cells = BASE;
        cells[1].0 = "x";
        cells[3].1 = "b3 & more";
        let next = state("L", &cells);
        let (html, patches, tree) = fast(&next);
        assert_eq!(patches.as_array().map(Vec::len), Some(2), "{patches}");
        assert_eq!((html, patches, tree), full_parse(&next));
    }

    #[test]
    fn no_diff_is_an_empty_plan_that_keeps_the_tree() {
        let view = mounted();
        let html = view.last_html.as_deref().map(own).expect("html");
        let tree = view.last_vdom.as_ref().expect("tree");
        let mut index = view.text_node_index.clone().expect("index");
        let plan = try_text_region_fast_path(&html, &html, tree, &mut index).expect("plan");
        assert!(plan.edits.is_empty() && plan.patches.is_empty());
        // The multi path declines a no-diff outright.
        assert!(try_multi_text_region_fast_path(&html, &html, tree, &mut index).is_none());
    }

    #[test]
    fn a_late_decline_leaves_the_index_and_tree_untouched() {
        // The first changed cell is valid; the second goes whitespace-only,
        // which the multi path refuses only when it reaches it (#2999).
        let view = mounted();
        let old_html = view.last_html.as_deref().map(own).expect("html");
        let tree = view.last_vdom.as_ref().expect("tree");
        let before = tree.to_html();
        let new_html = old_html
            .replacen(">a1<", ">changed<", 1)
            .replacen(">b3<", "> <", 1);
        assert_ne!(new_html, old_html);
        let mut index = view.text_node_index.clone().expect("index");
        let snapshot: Vec<_> = index.iter().map(span).collect();
        assert!(try_text_region_fast_path(&old_html, &new_html, tree, &mut index).is_none());
        assert!(try_multi_text_region_fast_path(&old_html, &new_html, tree, &mut index).is_none());
        let after: Vec<_> = index.iter().map(span).collect();
        assert_eq!(after, snapshot);
        assert_eq!(tree.to_html(), before);
    }

    #[test]
    fn a_declined_render_diffs_against_the_untouched_tree() {
        // Same change through the view: the fast paths decline and the full
        // parse diffs against `last_vdom`, which must still be the old tree.
        let mut cells = BASE;
        cells[1].0 = "changed";
        cells[3].1 = " ";
        let next = state("L", &cells);
        let mut view = mounted();
        view.update_state_rust(next.clone());
        view.set_changed_keys(vec![own("rows")]);
        let (html, patches, _) = view.render_with_diff_detached().expect("render");
        assert_eq!(timing(&view, "fast_path"), FAST_PATH_NONE);
        let patches: serde_json::Value =
            serde_json::from_str(&patches.expect("patches")).expect("json");
        let tree = view.last_vdom.as_ref().expect("tree").to_html();
        assert_eq!((html, patches, tree), full_parse(&next));
    }

    #[test]
    fn apply_refuses_a_plan_naming_a_non_text_node_and_writes_nothing() {
        let view = mounted();
        let mut tree = view.last_vdom.clone().expect("tree");
        let before = tree.to_html();
        let text_path = view.text_node_index.as_ref().expect("index")[0].path();
        let edits = [
            TextRegionEdit {
                path: text_path,
                text: own("written?"),
            },
            TextRegionEdit {
                path: vec![],
                text: own("root is an element"),
            },
        ];
        assert!(!apply_text_region_edits(&mut tree, &edits));
        assert_eq!(tree.to_html(), before);
    }
}

#[cfg(test)]
mod span_aware_call_sites_2557 {
    //! Structural pin: EVERY `Template::new` in this crate attaches the
    //! parse error's source span (#2557).
    //!
    //! Not a semantic test — a caller-SET pin (#1125). The first version of
    //! #2557 wrapped one of six sites, so `render_template` /
    //! `render_template_with_dirs` still raised a span-less `RuntimeError`
    //! and the debug page fell back to the pre-#2557 experience. A count
    //! floor would not have caught that (it was already >= 1); asserting the
    //! two counts are EQUAL is what makes a future unwrapped call site fail.

    const SRC: &str = include_str!("lib.rs");

    #[test]
    fn every_template_new_is_span_aware() {
        let total = SRC.matches("Template::new(").count();
        let wrapped = SRC.matches(").map_err(span_aware_pyerr)?").count();
        assert!(total > 0, "the grep found no `Template::new` at all");
        assert_eq!(
            total,
            wrapped,
            "{} `Template::new` call(s) do not go through `span_aware_pyerr` \
             — a parse error there reaches Python with no location (#1646)",
            total - wrapped
        );
    }
}

#[cfg(test)]
mod state_is_shared_not_copied_2737 {
    //! The per-render O(entire state) copy, as a mechanical property (#2737).
    //!
    //! `RustLiveViewBackend::state` is held as a [`djust_core::SharedValues`],
    //! so a render ADOPTS it (`Context::from_shared`) instead of deep-cloning
    //! every key and every `Value` and rebuilding them into a fresh map
    //! (`Context::from_dict(self.state.clone())`). That copy was charged on
    //! EVERY render whether or not the template read any of it, and it was the
    //! last such charge on the LiveView path after #2733 removed the
    //! per-loop-entry one.
    //!
    //! Asserted as identity and isolation, never as a duration: a timing
    //! threshold is flaky under saturation and proves nothing about which
    //! mechanism produced the number (#1795).
    use super::*;

    fn view_with_rows(n: usize) -> RustLiveViewBackend {
        let mut view = RustLiveViewBackend::new_rust("<p>hello</p>".to_string());
        let rows: Vec<Value> = (0..n).map(|i| Value::Integer(i as i64)).collect();
        view.update_state_rust(HashMap::from([("rows".to_string(), Value::List(rows))]));
        view
    }

    /// A render leaves the backend's own map in place — it borrows, it does not
    /// replace.
    ///
    /// **This does NOT pin the sharing**, and the gate-off says so: reinstating
    /// `Context::from_dict((*self.state).clone())` at the render entry leaves
    /// this green, because the backend's own `Arc` is untouched either way.
    /// Copy-on-write is invisible by construction — that is the point of it —
    /// so no behavioural test in this crate can tell "shared" from
    /// "deep-copied". The render entry is pinned by a PAIR instead:
    /// `from_shared_adopts_the_callers_map_rather_than_rebuilding_it`
    /// (behavioural, in `djust_core` — `from_shared` really does adopt) and
    /// `TestTheRenderEntriesShareTheStateMap` (structural, in
    /// `python/tests/test_state_shared_2737.py` — the render entries really do
    /// call it). Recorded here rather than left for the next reader to
    /// rediscover with a mutation (#1859).
    #[test]
    fn a_render_leaves_the_state_map_in_place() {
        let mut view = view_with_rows(64);
        let before = view.state.clone();
        view.render_rust().expect("render");
        assert!(
            std::sync::Arc::ptr_eq(&before, &view.state),
            "the render replaced the backend's state map"
        );
    }

    /// The load-bearing one: while something is still holding the map, a write
    /// MUST copy. That is what makes sharing safe, and it is the property the
    /// old rebuild-per-render provided for free by never sharing at all.
    ///
    /// Gate-off: replacing `Arc::make_mut` with `Arc::get_mut(..).unwrap()` in
    /// `set_state` panics here rather than passing, which is how this test is
    /// known to reach the SHARED path and not a uniquely-owned one — the same
    /// technique #2733 used for `ScopeFrame::values`.
    #[test]
    fn a_write_while_a_render_holds_the_map_copies_instead_of_aliasing() {
        let mut view = view_with_rows(4);
        let held = djust_core::Context::from_shared(view.state.clone());
        assert!(held.get("n").is_none());

        view.set_state("n".to_string(), Value::Integer(1));

        assert!(
            held.get("n").is_none(),
            "the write aliased into a context that was already holding the map"
        );
        assert!(matches!(view.state.get("n"), Some(Value::Integer(1))));
    }

    /// Every copy-on-write door — every `Arc::make_mut(&mut self.state)` in
    /// this file — preserves isolation from a held render, not just the one
    /// the fix was written against (#1104: N similar sites, N tests).
    ///
    /// "Every" is derived, not asserted: `python/tests/test_state_shared_2737.py`
    /// (`test_the_isolation_table_names_every_copy_on_write_door`) reads this
    /// file, collects the fn enclosing each `make_mut(&mut self.state)`, and
    /// requires the labels below to be exactly that set. The other two writers
    /// of `state` — `new` and `deserialize_msgpack` — build a FRESH `Arc`
    /// rather than mutating one, so no render can be holding it; the
    /// round-trip test below pins the second of those.
    ///
    /// Two assertions per door, because one of them is blind for one door:
    /// `clear_live_handles` only changes a value carrying an ADR-027 handle,
    /// which needs a `Py<PyAny>` this interpreter-less test cannot build, so
    /// "the held map still reads the same" would pass for it whether or not
    /// the write aliased. The identity check is not blind: `before` is a
    /// second holder, so `make_mut` MUST leave `view.state` at a different
    /// pointer — and an in-place write would not.
    #[test]
    fn every_copy_on_write_door_preserves_isolation_from_a_held_render() {
        /// One door, labelled by the fn that holds the `make_mut`, so the
        /// Python derivation can match labels to sites by name.
        type Door = (&'static str, Box<dyn Fn(&mut RustLiveViewBackend)>);

        let doors: Vec<Door> = vec![
            (
                "set_state",
                Box::new(|v: &mut RustLiveViewBackend| {
                    v.set_state("k".to_string(), Value::Integer(9))
                }),
            ),
            (
                "apply_state_update",
                Box::new(|v: &mut RustLiveViewBackend| {
                    v.update_state_rust(HashMap::from([("k".to_string(), Value::Integer(9))]))
                }),
            ),
            (
                "retain_state_keys",
                Box::new(|v: &mut RustLiveViewBackend| {
                    v.retain_state_keys(vec![]);
                }),
            ),
            (
                "clear_live_handles",
                Box::new(|v: &mut RustLiveViewBackend| v.clear_live_handles()),
            ),
            (
                "set_component_html",
                Box::new(|v: &mut RustLiveViewBackend| {
                    v.set_component_html("k".to_string(), "<i>k</i>".to_string())
                }),
            ),
            (
                "replace_state_items",
                Box::new(|v: &mut RustLiveViewBackend| {
                    assert!(v.replace_state_items("rows", vec![1], vec![Value::Integer(9)]));
                }),
            ),
            (
                "apply_state_list_deltas",
                Box::new(|v: &mut RustLiveViewBackend| {
                    let ops = vec![ListDeltaOp::Replace(1, Value::Integer(9))];
                    assert!(v.apply_state_list_deltas("rows", ops));
                }),
            ),
        ];
        for (label, mutate) in doors {
            let mut view = view_with_rows(4);
            let before = view.state.clone();
            let held = djust_core::Context::from_shared(view.state.clone());
            mutate(&mut view);
            assert!(
                matches!(held.get("rows"), Some(Value::List(_))),
                "{label} mutated a map a render was already holding"
            );
            assert!(
                !std::sync::Arc::ptr_eq(&before, &view.state),
                "{label} wrote in place while another holder had the map"
            );
        }
    }

    /// The msgpack round trip produces an INDEPENDENT view: the `Arc` is
    /// per-instance, and the wire still carries a plain map. The memory state
    /// backend round-trips on every cache hit precisely to get this isolation
    /// (#1410), so it is the property that must not have moved.
    #[test]
    fn a_round_tripped_view_does_not_share_the_originals_map() {
        let view = view_with_rows(4);

        // The bytes are built from `SerializableViewState` directly rather than
        // through `serialize_msgpack`, which needs a `Python` token: this test
        // runs under `--no-default-features`, where no interpreter is
        // initialized. It is the same struct, the same encoder and the same
        // `deserialize_msgpack` under test — only the token-taking wrapper is
        // stepped around, and the wrapper's own body is one `PyBytes::new` over
        // exactly these bytes.
        let serializable = SerializableViewState {
            template_source: view.template_source.to_string(),
            state: view
                .state
                .iter()
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect(),
            last_vdom: view.last_vdom.clone(),
            version: view.version,
            timestamp: view.timestamp,
            authenticated_partial_root: view.authenticated_partial_root,
            authenticated_model_fields: view.authenticated_model_fields.clone(),
            potential_authenticated_partial_root: view.potential_authenticated_partial_root,
            template_origin: view.template_origin.clone(),
            authenticated_view_path: view.authenticated_view_path.clone(),
        };
        let bytes = rmp_serde::to_vec(&serializable).expect("serialize");

        let clone = RustLiveViewBackend::deserialize_msgpack(&bytes).expect("deserialize");
        assert!(
            !std::sync::Arc::ptr_eq(&view.state, &clone.state),
            "a round-tripped view aliases the original's state map"
        );
        assert!(matches!(clone.state.get("rows"), Some(Value::List(_))));
    }
}

#[cfg(test)]
mod render_with_diff_detaches_3074 {
    //! `RustLiveView.render_with_diff` renders with the thread detached from
    //! the interpreter (#3074), so another thread can take the GIL while a
    //! render runs. Run with `cargo test -p djust_live --no-default-features`.
    use super::RustLiveViewBackend;
    use djust_core::Value;
    use pyo3::prelude::*;
    use std::collections::HashMap;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    use std::time::Duration;

    const TEMPLATE: &str =
        "<div dj-root><ul>{% for r in rows %}<li class=\"row\">{{ r }}</li>{% endfor %}</ul></div>";

    fn view(n: usize) -> RustLiveViewBackend {
        let mut view = RustLiveViewBackend::new_rust(TEMPLATE.to_string());
        let mut s = HashMap::new();
        s.insert(
            "rows".to_string(),
            Value::List((0..n).map(|i| Value::String(format!("row {i}"))).collect()),
        );
        view.update_state_rust(s);
        view
    }

    /// While one thread is inside `render_with_diff`, a second thread that
    /// was already waiting for the GIL gets it — before the render returns.
    /// On a GIL build without the detach, the waiter only runs after the
    /// render (and this thread's whole `attach` scope) ends, so it would see
    /// `rendered == true`. On a free-threaded build the waiter never blocks,
    /// and the assertion holds trivially.
    #[test]
    fn a_waiting_thread_attaches_while_the_render_runs() {
        Python::initialize();
        let mut view = view(5_000);
        let rendered = Arc::new(AtomicBool::new(false));
        Python::attach(|py| {
            let flag = Arc::clone(&rendered);
            let (ready_tx, ready_rx) = std::sync::mpsc::channel();
            let waiter = std::thread::spawn(move || {
                ready_tx.send(()).expect("signal");
                Python::attach(|_py| flag.load(Ordering::SeqCst))
            });
            // The waiter is running and about to wait for the GIL. Hold it a
            // while longer so the waiter blocks on it and, on CPython, posts
            // its drop request (after 5 ms), which makes the next release
            // hand the GIL over instead of racing for it.
            ready_rx.recv().expect("waiter started");
            std::thread::sleep(Duration::from_millis(100));
            let (html, _patches, _version) = view.render_with_diff(py).expect("render");
            rendered.store(true, Ordering::SeqCst);
            assert!(html.contains("row 4999"));
            let saw_rendered = py.detach(|| waiter.join().expect("waiter thread"));
            assert!(
                !saw_rendered,
                "the waiting thread only got the GIL after render_with_diff returned: \
                 the render did not detach"
            );
        });
    }

    /// The detached entry point renders exactly what the body renders when
    /// called directly: same html, same patches, same version sequence.
    #[test]
    fn detached_render_matches_the_direct_body() {
        Python::initialize();
        let mut a = view(50);
        let mut b = view(50);
        let first_a = Python::attach(|py| a.render_with_diff(py)).expect("render a");
        let first_b = b.render_with_diff_detached().expect("render b");
        assert_eq!(first_a, first_b);
        let mut s = HashMap::new();
        s.insert(
            "rows".to_string(),
            Value::List((0..51).map(|i| Value::String(format!("row {i}"))).collect()),
        );
        a.update_state_rust(s.clone());
        b.update_state_rust(s);
        let second_a = Python::attach(|py| a.render_with_diff(py)).expect("re-render a");
        let second_b = b.render_with_diff_detached().expect("re-render b");
        // New nodes take ids from a process-wide counter, so the two views'
        // inserted `<li>` differ only in its `dj-id`: compare the rest.
        assert_eq!(second_a.2, second_b.2, "same wire version");
        let (pa, pb) = (
            second_a.1.expect("patches a"),
            second_b.1.expect("patches b"),
        );
        for p in [&pa, &pb] {
            assert_eq!(p.matches("\"type\":").count(), 1, "one patch: {p}");
            assert!(p.contains("InsertChild") && p.contains("row 50"), "{p}");
        }
        assert!(second_a.0.ends_with("row 50</li></ul></div>"));
        assert!(second_b.0.ends_with("row 50</li></ul></div>"));
    }
}

#[cfg(test)]
mod lazy_selector_keys_3428 {
    use super::*;

    #[test]
    fn selectors_preserve_numeric_paths_and_whole_variable_uses() {
        let mut keys = std::collections::HashSet::new();
        watch_lazy_selector("choices.0|default:choices", &mut keys).unwrap();
        watch_lazy_selector("cfg.target|default:fallback", &mut keys).unwrap();
        watch_lazy_selector("'literal.html'|default:other", &mut keys).unwrap();
        assert_eq!(
            keys,
            ["choices.0", "choices", "cfg.target", "fallback", "other"]
                .into_iter()
                .map(str::to_owned)
                .collect()
        );
    }

    #[test]
    fn dynamic_plan_and_memo_ignore_unconsumed_rows_binding() {
        let dir = std::env::temp_dir().join(format!("djust-3428-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&dir).unwrap();
        std::fs::write(dir.join("plain.html"), "plain").unwrap();
        let source = "{% include tpl with rows=rows %}";
        let mut context = Context::new();
        context.set("tpl".into(), Value::String("plain.html".into()));
        context.set("rows".into(), Value::List(vec![Value::Integer(1); 5000]));
        let mut walk = LazyPlanWalk::default();
        let mut selectors = std::collections::HashSet::new();
        assert!(!needs_lazy_tree_walk(
            source,
            std::slice::from_ref(&dir),
            &context,
            0,
            None,
            false,
            LazyPlanVisit {
                walk: &mut walk,
                selectors: &mut selectors
            }
        )
        .unwrap());
        assert_eq!(selectors, ["tpl".to_owned()].into_iter().collect());
        let memo = &walk.memo[&(source.to_owned(), 0)][0];
        assert_eq!(memo.keys, vec!["tpl"]);
        let saved = memo.context.clone();
        context.set("rows".into(), Value::List(vec![Value::Integer(2); 5000]));
        assert_eq!(saved, lazy_selector_context(&context, &memo.keys));
        assert!(
            !needs_lazy_tree(source, std::slice::from_ref(&dir), &context, 0, None, false).unwrap()
        );
        let key = (
            djust_templates::registry_scope::current(),
            source.to_owned(),
            vec![dir.clone()],
            None,
            false,
        );
        let plan = LAZY_TREE_PLANS.get(&key).unwrap();
        assert_eq!(plan.context.as_ref().unwrap().0, vec!["tpl"]);
        drop(plan);
        LAZY_TREE_PLANS.remove(&key);
        std::fs::remove_dir_all(dir).unwrap();
    }
}

#[cfg(test)]
mod authenticated_partial_root_snapshot_tests {
    use super::*;

    #[test]
    fn old_sequence_snapshots_default_to_ordinary_root_mode() {
        let old_wire = (
            "<main dj-root>hi</main>".to_owned(),
            HashMap::<String, Value>::new(),
            Option::<VNode>::None,
            7_u64,
            42.0_f64,
        );
        let bytes = rmp_serde::to_vec(&old_wire).unwrap();
        let view = RustLiveViewBackend::deserialize_msgpack(&bytes).unwrap();
        assert!(!view.authenticated_partial_root());
        assert!(view.authenticated_model_fields.is_empty());
        assert_eq!(view.version, 7);
    }
}
