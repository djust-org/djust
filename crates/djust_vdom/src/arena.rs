//! Flat arena VDOM representation and template-shared static VDOM tables (#4527).
//!
//! Replaces recursive heap-allocated `VNode` trees (136 B/node struct plus per-node
//! `String`/`Vec` allocations) for long-lived `last_vdom` baselines with a contiguous
//! slab of 32-byte `ArenaNode`s, 12-byte `ArenaAttr`s, and a deduplicated UTF-8 string
//! pool. Static strings and pure-static element subtrees derived solely from a
//! template's immutable markup live once per template in `Arc<StaticVdomTable>` and
//! are shared across all connected views without sharing any user data.

use crate::retained::TreeBytes;
use crate::{
    contains_noscript_tag, from_base62, raw_text_stays_inside, to_base62, write_attribute,
    write_escaped, Attrs, ChildContext, Content, Namespace, Patch, Place, VNode,
};
use ahash::{AHashMap, AHashSet};
use smallvec::SmallVec;
use std::borrow::Cow;
use std::hash::{Hash, Hasher};
use std::mem::size_of;
use std::sync::Arc;

/// High bit on a `StrSpan::offset` indicating the bytes reside in the
/// template-shared `StaticVdomTable::string_data` rather than the view's own
/// `VdomArena::strings`.
pub(crate) const SHARED_BIT: u32 = 1u32 << 31;
pub(crate) const OFFSET_MASK: u32 = !SHARED_BIT;

/// Sentinel value for `ArenaNode::djust_id_num` when no numeric `djust_id` is stored.
pub(crate) const NO_DJUST_ID: u32 = u32::MAX;

/// Binary pack magic header for `VdomArena::pack` / `VdomArena::unpack`.
const PACK_MAGIC: &[u8; 4] = b"DJVA";
const PACK_VERSION: u8 = 1;

/// Bitflags on [`ArenaNode::flags`].
pub(crate) const FLAG_TEXT: u16 = 1 << 0;
pub(crate) const FLAG_COMMENT: u16 = 1 << 1;
pub(crate) const FLAG_HAS_TEXT: u16 = 1 << 2;
pub(crate) const FLAG_HAS_KEY: u16 = 1 << 3;
pub(crate) const FLAG_DJUST_ID_NUMERIC: u16 = 1 << 4;
pub(crate) const FLAG_DJUST_ID_STR: u16 = 1 << 5;
pub(crate) const FLAG_HAS_DJ_ID_ATTR: u16 = 1 << 6;
pub(crate) const FLAG_HAS_CACHED_HTML: u16 = 1 << 7;
pub(crate) const FLAG_STATIC_SUBTREE: u16 = 1 << 8;

/// Byte range `(offset, len)` into either `VdomArena::strings` (when
/// `offset & SHARED_BIT == 0`) or `StaticVdomTable::string_data` (when
/// `offset & SHARED_BIT != 0`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
#[repr(C)]
pub struct StrSpan {
    pub offset: u32,
    pub len: u32,
}

impl StrSpan {
    #[inline]
    pub const fn new(offset: u32, len: u32) -> Self {
        Self { offset, len }
    }

    #[inline]
    pub const fn is_shared(self) -> bool {
        (self.offset & SHARED_BIT) != 0
    }

    #[inline]
    pub const fn raw_offset(self) -> usize {
        (self.offset & OFFSET_MASK) as usize
    }

    #[inline]
    pub const fn byte_len(self) -> usize {
        self.len as usize
    }
}

/// Compact 32-byte VDOM node stored contiguously in [`VdomArena::nodes`].
///
/// Two nodes fit in a single 64-byte CPU cache line. A parent's direct children
/// are stored contiguously in `nodes[first_child .. first_child + child_count]`,
/// giving O(1) indexed access with no auxiliary child-index vector.
///
/// When `FLAG_STATIC_SUBTREE` is set, this node is a 32-byte stub referencing
/// an immutable template-owned subtree at `shared.subtrees[first_child]` with
/// base `djust_id` offset `djust_id_num`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(C)]
pub struct ArenaNode {
    /// Index into `VdomArena::sym_spans` (interned tag string).
    pub tag: u32,
    /// Start index of contiguous children in `VdomArena::nodes`, or subtree
    /// index into `StaticVdomTable::subtrees` when `FLAG_STATIC_SUBTREE` is set.
    pub first_child: u32,
    /// Direct child count (0 when `FLAG_STATIC_SUBTREE` is set; logical count
    /// lives on the shared subtree root).
    pub child_count: u32,
    /// Start index of sorted attributes in `VdomArena::attrs`.
    pub attr_start: u32,
    /// Number of stored attributes in `VdomArena::attrs` (excluding elided `dj-id`).
    pub attr_len: u16,
    /// Node kind and optional-field bitflags.
    pub flags: u16,
    /// Text byte offset (with `SHARED_BIT` if in `StaticVdomTable`).
    pub text_offset: u32,
    /// Text byte length.
    pub text_len: u32,
    /// Canonical decoded base62 `djust_id` (or `id_delta` for `FLAG_STATIC_SUBTREE`),
    /// or `NO_DJUST_ID` when absent/non-numeric.
    pub djust_id_num: u32,
}

/// Compact 12-byte sorted attribute entry stored contiguously in [`VdomArena::attrs`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(C)]
pub struct ArenaAttr {
    /// Index into `VdomArena::sym_spans` (interned attribute name).
    pub key: u32,
    /// Value byte offset (with `SHARED_BIT` if in `StaticVdomTable`).
    pub val_offset: u32,
    /// Value byte length.
    pub val_len: u32,
}

/// One immutable template-owned static element subtree stored inside
/// [`StaticVdomTable`], parsed with relative `djust_id`s starting at 0.
#[derive(Debug, Clone)]
pub struct StaticSubtree {
    /// Self-contained arena (with `shared: None` to prevent reference cycles).
    pub arena: VdomArena,
    /// Total logical nodes in `arena`.
    pub node_count: usize,
    /// Total logical text/comment nodes in `arena`.
    pub text_node_count: usize,
    /// Maximum relative numeric `djust_id` in `arena`.
    pub max_rel_id: Option<u32>,
}

/// Immutable per-template static string and VDOM subtree pool (#4527).
///
/// Constructed solely from static template AST chunks (`Node::Text` and
/// constant template tags) before any render `Context` exists, then shared via
/// `Arc<StaticVdomTable>` across every connected view of that template. Never
/// contains user-specific data.
#[derive(Debug)]
pub struct StaticVdomTable {
    /// Contiguous UTF-8 buffer of deduplicated static tags, attribute names,
    /// static attribute values, and static text/comment literals.
    pub(crate) string_data: String,
    /// O(1) lookup from string slice to shared `StrSpan` (with `SHARED_BIT` set).
    string_index: AHashMap<Box<str>, StrSpan>,
    /// Deduplicated immutable static element subtrees extracted from static HTML chunks.
    pub(crate) subtrees: Vec<StaticSubtree>,
    /// Structural hash -> indices in `subtrees` for O(1) candidate lookup.
    subtree_by_hash: AHashMap<u64, SmallVec<[u32; 2]>>,
}

/// Common HTML tag names seeded into every [`StaticVdomTable`].
const COMMON_TAGS: &[&str] = &[
    "#text",
    "#comment",
    "a",
    "article",
    "aside",
    "b",
    "blockquote",
    "body",
    "br",
    "button",
    "caption",
    "code",
    "col",
    "colgroup",
    "dd",
    "del",
    "details",
    "div",
    "dl",
    "dt",
    "em",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "i",
    "img",
    "input",
    "ins",
    "label",
    "legend",
    "li",
    "main",
    "mark",
    "nav",
    "ol",
    "optgroup",
    "option",
    "output",
    "p",
    "picture",
    "pre",
    "progress",
    "s",
    "section",
    "select",
    "small",
    "source",
    "span",
    "strong",
    "sub",
    "summary",
    "sup",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "time",
    "tr",
    "u",
    "ul",
];

/// Common HTML and djust attribute names seeded into every [`StaticVdomTable`].
const COMMON_ATTRS: &[&str] = &[
    "",
    "action",
    "alt",
    "aria-checked",
    "aria-current",
    "aria-describedby",
    "aria-disabled",
    "aria-expanded",
    "aria-hidden",
    "aria-label",
    "aria-labelledby",
    "aria-live",
    "aria-selected",
    "autocomplete",
    "checked",
    "class",
    "colspan",
    "data-component-id",
    "data-island-id",
    "data-kind",
    "datetime",
    "disabled",
    "dj-blur",
    "dj-change",
    "dj-click",
    "dj-focus",
    "dj-hook",
    "dj-id",
    "dj-input",
    "dj-key",
    "dj-keydown",
    "dj-keyup",
    "dj-loading",
    "dj-model",
    "dj-root",
    "dj-submit",
    "dj-update",
    "dj-view",
    "dj-virtual",
    "for",
    "height",
    "hidden",
    "href",
    "id",
    "loading",
    "max",
    "maxlength",
    "method",
    "min",
    "minlength",
    "multiple",
    "name",
    "placeholder",
    "readonly",
    "rel",
    "required",
    "role",
    "rows",
    "rowspan",
    "scope",
    "selected",
    "src",
    "step",
    "style",
    "tabindex",
    "target",
    "title",
    "type",
    "value",
    "width",
];

/// Void HTML elements (no closing tag).
const VOID_ELEMENTS: &[&str] = &[
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source",
    "track", "wbr",
];

/// Minimum byte length for extracting a standalone static element subtree.
const MIN_STATIC_SUBTREE_BYTES: usize = 48;

/// Maximum number of distinct static subtrees cached per template to keep
/// template compilation time bounded on pathological inputs.
const MAX_STATIC_SUBTREES_PER_TEMPLATE: usize = 512;

impl StaticVdomTable {
    /// Build an immutable shared static string + VDOM subtree table from a
    /// template's static HTML chunks (`Node::Text` / constant tags).
    pub fn from_static_chunks(chunks: &[&str]) -> Arc<Self> {
        let mut table = Self {
            string_data: String::with_capacity(2048),
            string_index: AHashMap::with_capacity(256),
            subtrees: Vec::new(),
            subtree_by_hash: AHashMap::new(),
        };

        for &tag in COMMON_TAGS {
            table.intern(tag);
        }
        for &attr in COMMON_ATTRS {
            table.intern(attr);
        }

        let mut seen_slices: AHashSet<&str> = AHashSet::new();
        for &chunk in chunks {
            if chunk.is_empty() {
                continue;
            }
            // Extract balanced top-level static elements for subtree sharing.
            if table.subtrees.len() < MAX_STATIC_SUBTREES_PER_TEMPLATE {
                for elem_slice in extract_balanced_static_elements(chunk) {
                    if table.subtrees.len() >= MAX_STATIC_SUBTREES_PER_TEMPLATE {
                        break;
                    }
                    if !seen_slices.insert(elem_slice) {
                        continue;
                    }
                    table.try_register_static_subtree(elem_slice);
                }
            }
            // Also harvest static attribute values and plain text runs from
            // chunks that are not themselves balanced elements (e.g. wrapper
            // opening/closing tags around dynamic slots).
            harvest_static_strings(chunk, &mut table);
        }

        table.string_data.shrink_to_fit();
        table.subtrees.shrink_to_fit();
        Arc::new(table)
    }

    fn intern(&mut self, s: &str) -> StrSpan {
        if let Some(&span) = self.string_index.get(s) {
            return span;
        }
        let offset = self.string_data.len();
        let len = s.len();
        // Guard against overflowing the 31-bit offset space.
        if offset > (OFFSET_MASK as usize) || len > (u32::MAX as usize) {
            return StrSpan::new(0, 0);
        }
        self.string_data.push_str(s);
        let span = StrSpan::new((offset as u32) | SHARED_BIT, len as u32);
        self.string_index.insert(Box::<str>::from(s), span);
        span
    }

    #[inline]
    pub(crate) fn lookup(&self, s: &str) -> Option<StrSpan> {
        self.string_index.get(s).copied()
    }

    #[inline]
    pub(crate) fn resolve_span(&self, span: StrSpan) -> Option<&str> {
        let start = span.raw_offset();
        let end = start.checked_add(span.byte_len())?;
        self.string_data.get(start..end)
    }

    fn try_register_static_subtree(&mut self, html_slice: &str) {
        if contains_unsafe_static_marker(html_slice) {
            return;
        }
        // Parse in isolation without perturbing the caller's thread-local ID counter.
        let saved_counter = crate::get_id_counter();
        crate::reset_id_counter();
        let parsed = crate::parser::parse_html_fragment(html_slice, "div");
        crate::set_id_counter(saved_counter);

        let Ok(mut roots) = parsed else {
            return;
        };
        if roots.len() != 1 {
            return;
        }
        let root = roots.pop();
        let Some(root) = root else {
            return;
        };
        if root.is_text() || root.is_comment() {
            return;
        }
        if !is_subtree_static_shareable(&root) {
            return;
        }
        // Require at least 3 nodes so a 32-byte stub saves meaningful memory.
        let (node_count, text_node_count) = count_vnode_nodes(&root);
        if node_count < 3 {
            return;
        }

        // Intern all strings of this static subtree into `string_data` too so
        // any non-matched occurrences elsewhere in the page also share strings.
        intern_vnode_strings(&root, self);

        let hash = structural_hash_vnode(&root);
        // Check if an structurally identical subtree is already registered.
        if let Some(candidates) = self.subtree_by_hash.get(&hash) {
            for &idx in candidates {
                if let Some(existing) = self.subtrees.get(idx as usize) {
                    if matches_static_subtree(&root, existing, 0) {
                        return;
                    }
                }
            }
        }

        let arena = VdomArena::from_vnode(&root);
        let max_rel_id = arena.max_djust_id().and_then(|v| u32::try_from(v).ok());
        // Verify relative IDs are canonical numeric base62 starting at 0.
        let Some(root_rel) = arena
            .nodes
            .first()
            .and_then(|n| ((n.flags & FLAG_DJUST_ID_NUMERIC) != 0).then_some(n.djust_id_num))
        else {
            return;
        };
        if root_rel != 0 {
            return;
        }

        let idx = self.subtrees.len() as u32;
        self.subtrees.push(StaticSubtree {
            arena,
            node_count,
            text_node_count,
            max_rel_id,
        });
        self.subtree_by_hash.entry(hash).or_default().push(idx);
    }

    /// Find a registered static subtree whose structure, non-`dj-id` attributes,
    /// text, and sequential `djust_id`s match `node` shifted by `base_id`.
    pub(crate) fn find_matching_subtree(&self, node: &VNode) -> Option<(u32, u32)> {
        if self.subtrees.is_empty() || node.is_text() || node.is_comment() {
            return None;
        }
        if node.children.is_empty() || node.cached_html.is_some() || node.key.is_some() {
            return None;
        }
        let base_id = canonical_base62_u32(node.djust_id.as_deref()?)?;
        let hash = structural_hash_vnode(node);
        let candidates = self.subtree_by_hash.get(&hash)?;
        for &idx in candidates {
            if let Some(subtree) = self.subtrees.get(idx as usize) {
                if matches_static_subtree(node, subtree, base_id) {
                    return Some((idx, base_id));
                }
            }
        }
        None
    }

    /// Deterministic heap bytes owned by this ONE shared table across all views.
    pub fn retained_bytes(&self) -> usize {
        let mut total = size_of::<Self>()
            + self.string_data.capacity()
            + self.string_index.capacity() * (size_of::<Box<str>>() + size_of::<StrSpan>() + 8)
            + self.string_index.keys().map(|k| k.len()).sum::<usize>()
            + self.subtrees.capacity() * size_of::<StaticSubtree>()
            + self
                .subtrees
                .iter()
                .map(|s| s.arena.retained_bytes().total())
                .sum::<usize>()
            + self.subtree_by_hash.capacity()
                * (size_of::<u64>() + size_of::<SmallVec<[u32; 2]>>());
        for v in self.subtree_by_hash.values() {
            if v.spilled() {
                total += v.capacity() * size_of::<u32>();
            }
        }
        total
    }

    /// Number of deduplicated static subtrees stored in this table.
    pub fn subtree_count(&self) -> usize {
        self.subtrees.len()
    }

    /// Number of deduplicated UTF-8 string bytes stored in this table.
    pub fn string_bytes(&self) -> usize {
        self.string_data.len()
    }
}

/// Flat contiguous arena VDOM (#4527).
///
/// Stores an entire rendered VDOM tree in four flat contiguous buffers (`nodes`,
/// `attrs`, `sym_spans`, `strings`), plus empty-by-default sorted side tables
/// for rare fields (`keys`, non-base62 `djust_id`s, `dj-update="ignore"`
/// `cached_html`). Optionally references a template-shared
/// `Arc<StaticVdomTable>` for zero-copy static string and static subtree sharing.
#[derive(Debug, Clone)]
pub struct VdomArena {
    pub(crate) nodes: Vec<ArenaNode>,
    pub(crate) attrs: Vec<ArenaAttr>,
    pub(crate) sym_spans: Vec<StrSpan>,
    pub(crate) strings: String,
    pub(crate) shared: Option<Arc<StaticVdomTable>>,
    pub(crate) keys: Vec<(u32, StrSpan)>,
    pub(crate) str_djust_ids: Vec<(u32, StrSpan)>,
    pub(crate) cached_htmls: Vec<(u32, StrSpan)>,
    dead_string_bytes: usize,
}

impl PartialEq for VdomArena {
    fn eq(&self, other: &Self) -> bool {
        if self.nodes.is_empty() && other.nodes.is_empty() {
            return true;
        }
        if self.nodes.is_empty() || other.nodes.is_empty() {
            return false;
        }
        self.root().logical_eq(other.root())
    }
}

impl Eq for VdomArena {}

/// Lightweight `Copy` handle to a node inside a [`VdomArena`] (or a shared
/// [`StaticSubtree`] inside its [`StaticVdomTable`]).
#[derive(Debug, Clone, Copy)]
pub struct ArenaNodeRef<'a> {
    pub(crate) arena: &'a VdomArena,
    pub(crate) idx: u32,
    pub(crate) id_delta: u32,
}

/// Lightweight `Copy` slice of contiguous child nodes inside a [`VdomArena`].
#[derive(Debug, Clone, Copy)]
pub struct ArenaChildren<'a> {
    pub(crate) arena: &'a VdomArena,
    pub(crate) start: u32,
    pub(crate) len: u32,
    pub(crate) id_delta: u32,
}

impl<'a> ArenaChildren<'a> {
    #[inline]
    pub fn len(self) -> usize {
        self.len as usize
    }

    #[inline]
    pub fn is_empty(self) -> bool {
        self.len == 0
    }

    #[inline]
    pub fn get(self, index: usize) -> Option<ArenaNodeRef<'a>> {
        if index < self.len as usize {
            Some(
                ArenaNodeRef {
                    arena: self.arena,
                    idx: self.start + index as u32,
                    id_delta: self.id_delta,
                }
                .resolve(),
            )
        } else {
            None
        }
    }

    #[inline]
    pub fn subslice(self, start: usize, end: usize) -> Self {
        let clamped_start = start.min(self.len as usize);
        let clamped_end = end.min(self.len as usize).max(clamped_start);
        Self {
            arena: self.arena,
            start: self.start + clamped_start as u32,
            len: (clamped_end - clamped_start) as u32,
            id_delta: self.id_delta,
        }
    }
}

impl<'a> ArenaNodeRef<'a> {
    /// If this handle points at a `FLAG_STATIC_SUBTREE` stub, transparently
    /// resolve to the root of the shared [`StaticSubtree::arena`] carrying
    /// `id_delta = stub.djust_id_num`.
    #[inline]
    pub(crate) fn resolve(self) -> Self {
        let Some(node) = self.arena.nodes.get(self.idx as usize) else {
            return self;
        };
        if (node.flags & FLAG_STATIC_SUBTREE) != 0 {
            if let Some(shared) = self.arena.shared.as_deref() {
                if let Some(sub) = shared.subtrees.get(node.first_child as usize) {
                    return Self {
                        arena: &sub.arena,
                        idx: 0,
                        id_delta: self.id_delta.wrapping_add(node.djust_id_num),
                    };
                }
            }
        }
        self
    }

    #[inline]
    fn raw_node(self) -> &'a ArenaNode {
        &self.arena.nodes[self.idx as usize]
    }

    /// Pointer-identity check: true when two handles refer to the exact same
    /// node in the exact same arena (e.g., two views or renders pointing into
    /// the same shared `StaticSubtree` with identical `id_delta` or regardless
    /// of `id_delta` for content equality).
    #[inline]
    pub fn same_static_content(self, other: Self) -> bool {
        std::ptr::eq(self.arena, other.arena) && self.idx == other.idx
    }

    /// If this handle points inside an immutable `StaticSubtree` arena
    /// (`self.arena.shared.is_none()` and `self.id_delta` came from a stub or
    /// static arena), return `(arena_ptr, idx)` for O(1) static diff skipping.
    #[inline]
    pub(crate) fn static_identity(self) -> Option<(usize, u32)> {
        if self.arena.shared.is_none() {
            Some((self.arena as *const VdomArena as usize, self.idx))
        } else {
            None
        }
    }

    #[inline]
    pub fn tag(self) -> &'a str {
        let node = self.raw_node();
        self.arena.sym_str(node.tag)
    }

    #[inline]
    pub fn is_text(self) -> bool {
        (self.raw_node().flags & FLAG_TEXT) != 0
    }

    #[inline]
    pub fn is_comment(self) -> bool {
        (self.raw_node().flags & FLAG_COMMENT) != 0
    }

    #[inline]
    pub fn text(self) -> Option<&'a str> {
        let node = self.raw_node();
        if (node.flags & FLAG_HAS_TEXT) == 0 {
            return None;
        }
        Some(
            self.arena
                .span_str(StrSpan::new(node.text_offset, node.text_len)),
        )
    }

    #[inline]
    pub fn key(self) -> Option<&'a str> {
        let node = self.raw_node();
        if (node.flags & FLAG_HAS_KEY) == 0 {
            return None;
        }
        let span = lookup_side_table(&self.arena.keys, self.idx)?;
        Some(self.arena.span_str(span))
    }

    #[inline]
    pub fn cached_html(self) -> Option<&'a str> {
        let node = self.raw_node();
        if (node.flags & FLAG_HAS_CACHED_HTML) == 0 {
            return None;
        }
        let span = lookup_side_table(&self.arena.cached_htmls, self.idx)?;
        Some(self.arena.span_str(span))
    }

    #[inline]
    pub fn has_djust_id(self) -> bool {
        let f = self.raw_node().flags;
        (f & (FLAG_DJUST_ID_NUMERIC | FLAG_DJUST_ID_STR)) != 0
    }

    #[inline]
    pub fn djust_id(self) -> Option<Cow<'a, str>> {
        let node = self.raw_node();
        if (node.flags & FLAG_DJUST_ID_NUMERIC) != 0 {
            let num = (node.djust_id_num as u64) + (self.id_delta as u64);
            return Some(Cow::Owned(to_base62(num)));
        }
        if (node.flags & FLAG_DJUST_ID_STR) != 0 {
            let span = lookup_side_table(&self.arena.str_djust_ids, self.idx)?;
            return Some(Cow::Borrowed(self.arena.span_str(span)));
        }
        None
    }

    #[inline]
    pub fn djust_id_numeric(self) -> Option<u64> {
        let node = self.raw_node();
        if (node.flags & FLAG_DJUST_ID_NUMERIC) != 0 {
            return Some((node.djust_id_num as u64) + (self.id_delta as u64));
        }
        if (node.flags & FLAG_DJUST_ID_STR) != 0 {
            let span = lookup_side_table(&self.arena.str_djust_ids, self.idx)?;
            return from_base62(self.arena.span_str(span));
        }
        None
    }

    #[inline]
    pub(crate) fn raw_attrs(self) -> &'a [ArenaAttr] {
        let node = self.raw_node();
        let start = node.attr_start as usize;
        let end = start + node.attr_len as usize;
        &self.arena.attrs[start..end]
    }

    #[inline]
    pub(crate) fn has_elided_dj_id_attr(self) -> bool {
        (self.raw_node().flags & FLAG_HAS_DJ_ID_ATTR) != 0
    }

    /// Look up a non-`dj-id` attribute value by name as a zero-copy `&'a str`.
    #[inline]
    pub fn attr_borrowed(self, key: &str) -> Option<&'a str> {
        let attrs = self.raw_attrs();
        let pos = attrs
            .binary_search_by(|a| self.arena.sym_str(a.key).cmp(key))
            .ok()?;
        let a = attrs[pos];
        Some(self.arena.span_str(StrSpan::new(a.val_offset, a.val_len)))
    }

    /// Look up an attribute value by name (zero allocation for all attributes
    /// except the elided numeric `dj-id`).
    #[inline]
    pub fn attr(self, key: &str) -> Option<Cow<'a, str>> {
        if key == "dj-id" && self.has_elided_dj_id_attr() {
            return self.djust_id();
        }
        self.attr_borrowed(key).map(Cow::Borrowed)
    }

    #[inline]
    pub fn has_attr(self, key: &str) -> bool {
        if key == "dj-id" && self.has_elided_dj_id_attr() {
            return true;
        }
        self.raw_attrs()
            .binary_search_by(|a| self.arena.sym_str(a.key).cmp(key))
            .is_ok()
    }

    /// Check `self.attr(key) == Some(value)` without allocating even for `dj-id`.
    #[inline]
    pub fn attr_eq(self, key: &str, value: &str) -> bool {
        if key == "dj-id" && self.has_elided_dj_id_attr() {
            return self.djust_id().is_some_and(|id| id.as_ref() == value);
        }
        let attrs = self.raw_attrs();
        match attrs.binary_search_by(|a| self.arena.sym_str(a.key).cmp(key)) {
            Ok(pos) => {
                let a = attrs[pos];
                self.arena.span_str(StrSpan::new(a.val_offset, a.val_len)) == value
            }
            Err(_) => false,
        }
    }

    /// Visit every attribute in exact lexicographical key order (including the
    /// elided `dj-id` attribute if present).
    pub fn for_each_attr_sorted(self, mut f: impl FnMut(&'a str, Cow<'a, str>)) {
        let attrs = self.raw_attrs();
        let mut emitted_dj_id = !self.has_elided_dj_id_attr();
        for a in attrs {
            let k = self.arena.sym_str(a.key);
            if !emitted_dj_id && "dj-id" < k {
                if let Some(id) = self.djust_id() {
                    f("dj-id", id);
                }
                emitted_dj_id = true;
            }
            let v = self.arena.span_str(StrSpan::new(a.val_offset, a.val_len));
            f(k, Cow::Borrowed(v));
        }
        if !emitted_dj_id {
            if let Some(id) = self.djust_id() {
                f("dj-id", id);
            }
        }
    }

    #[inline]
    pub fn child_count(self) -> usize {
        self.raw_node().child_count as usize
    }

    #[inline]
    pub fn child(self, index: usize) -> Option<ArenaNodeRef<'a>> {
        self.children().get(index)
    }

    #[inline]
    pub fn children(self) -> ArenaChildren<'a> {
        let node = self.raw_node();
        ArenaChildren {
            arena: self.arena,
            start: node.first_child,
            len: node.child_count,
            id_delta: self.id_delta,
        }
    }

    /// Materialize this subtree as an owned [`VNode`].
    pub fn to_vnode(self) -> VNode {
        let mut attrs = Attrs::new();
        self.for_each_attr_sorted(|k, v| {
            attrs.insert(k.to_string(), v.into_owned());
        });
        let children = self.children();
        let mut child_vnodes = Vec::with_capacity(children.len());
        for i in 0..children.len() {
            if let Some(c) = children.get(i) {
                child_vnodes.push(c.to_vnode());
            }
        }
        VNode {
            tag: self.tag().to_string(),
            attrs,
            children: child_vnodes,
            text: self.text().map(Box::<str>::from),
            key: self.key().map(Box::<str>::from),
            djust_id: self.djust_id().map(|id| Box::<str>::from(id.as_ref())),
            cached_html: self.cached_html().map(Box::<str>::from),
        }
    }

    /// Serialize this node directly to HTML without converting to [`VNode`].
    pub fn to_html_in(self, ns: Option<Namespace>) -> String {
        let mut html = String::new();
        let place = Place {
            read_as: ns,
            actual: ns,
            verbatim: false,
            scripting: true,
        };
        self.write_html(&mut html, place);
        html
    }

    /// Serialize this node as an `InsertSubtree` payload for the browser client.
    pub(crate) fn to_html_for_client(self, parent: Option<ChildContext>) -> String {
        let mut html = String::new();
        let ns = parent.map(|ctx| ctx.child_namespace_tag(self.tag()));
        let place = Place {
            read_as: ns,
            actual: ns,
            verbatim: false,
            scripting: false,
        };
        self.write_html(&mut html, place);
        html
    }

    fn write_html(self, html: &mut String, place: Place) {
        if let Some(cached) = self.cached_html() {
            if place.read_as.is_some()
                && place.read_as == place.actual
                && (place.scripting || !contains_noscript_tag(cached))
            {
                html.push_str(cached);
                return;
            }
        }

        if self.is_text() {
            let text = self.text().unwrap_or_default();
            if place.verbatim {
                html.push_str(text);
            } else {
                write_escaped(html, text, false);
            }
            return;
        }

        if self.is_comment() {
            html.push_str("<!--");
            html.push_str(self.text().unwrap_or_default());
            html.push_str("-->");
            return;
        }

        let tag = self.tag();
        let is_void = VOID_ELEMENTS.contains(&tag);
        let content = self.place_content(place);
        let verbatim = content == Content::Verbatim;

        html.push('<');
        html.push_str(tag);
        self.for_each_attr_sorted(|k, v| {
            write_attribute(html, k, v.as_ref());
        });

        if is_void {
            html.push_str(" />");
            return;
        }

        html.push('>');

        let encoding = self.attr("encoding");
        let enc_ref = encoding.as_deref();
        let read_as = place.read_as.map(|ns| ns.children_of_tag(tag, enc_ref));
        let actual = place.actual.map(|ns| ns.children_of_tag(tag, enc_ref));
        let children = self.children();
        let write_children = |out: &mut String| {
            for i in 0..children.len() {
                if let Some(child) = children.get(i) {
                    let ctag = child.tag();
                    let child_place = Place {
                        read_as: read_as.map(|c| c.child_namespace_tag(ctag)),
                        actual: actual.map(|c| c.child_namespace_tag(ctag)),
                        verbatim,
                        scripting: place.scripting,
                    };
                    child.write_html(out, child_place);
                }
            }
        };

        if content == Content::EscapedMarkup {
            let mut inner = String::new();
            write_children(&mut inner);
            write_escaped(html, &inner, false);
        } else {
            write_children(html);
        }

        html.push_str("</");
        html.push_str(tag);
        html.push('>');
    }

    fn place_content(self, place: Place) -> Content {
        let tag = self.tag();
        let raw_text = djust_base::raw_text::is_raw_text_element(tag);
        let rcdata = tag.eq_ignore_ascii_case("title") || tag.eq_ignore_ascii_case("textarea");
        if place.read_as != Some(Namespace::Html) || !(raw_text || rcdata) {
            return Content::Markup;
        }
        if tag.eq_ignore_ascii_case("noscript")
            && (!place.scripting || place.actual != Some(Namespace::Html))
        {
            return Content::Markup;
        }
        if place.actual == Some(Namespace::Html) {
            return if raw_text {
                Content::Verbatim
            } else {
                Content::Markup
            };
        }
        let children = self.children();
        for i in 0..children.len() {
            if let Some(c) = children.get(i) {
                if !c.is_text() {
                    return Content::EscapedMarkup;
                }
            }
        }
        if rcdata {
            return Content::Markup;
        }
        let mut text = String::new();
        for i in 0..children.len() {
            if let Some(c) = children.get(i) {
                text.push_str(c.text().unwrap_or_default());
            }
        }
        if raw_text_stays_inside(tag, &text) {
            Content::Verbatim
        } else {
            Content::Markup
        }
    }

    fn logical_eq(self, other: Self) -> bool {
        if self.same_static_content(other) && self.id_delta == other.id_delta {
            return true;
        }
        if self.tag() != other.tag()
            || self.is_text() != other.is_text()
            || self.is_comment() != other.is_comment()
            || self.text() != other.text()
            || self.key() != other.key()
            || self.djust_id() != other.djust_id()
            || self.child_count() != other.child_count()
        {
            return false;
        }
        // Compare attributes in sorted order.
        let mut a_attrs: SmallVec<[(&str, Cow<'_, str>); 4]> = SmallVec::new();
        let mut b_attrs: SmallVec<[(&str, Cow<'_, str>); 4]> = SmallVec::new();
        self.for_each_attr_sorted(|k, v| a_attrs.push((k, v)));
        other.for_each_attr_sorted(|k, v| b_attrs.push((k, v)));
        if a_attrs.len() != b_attrs.len() {
            return false;
        }
        for ((ak, av), (bk, bv)) in a_attrs.iter().zip(b_attrs.iter()) {
            if ak != bk || av.as_ref() != bv.as_ref() {
                return false;
            }
        }
        let ac = self.children();
        let bc = other.children();
        for i in 0..ac.len() {
            match (ac.get(i), bc.get(i)) {
                (Some(a), Some(b)) => {
                    if !a.logical_eq(b) {
                        return false;
                    }
                }
                _ => return false,
            }
        }
        true
    }
}

/// Builder helper used during [`VdomArena::from_vnode_shared`] (dropped as soon
/// as construction finishes so no hash tables are retained per view).
struct ArenaBuilder<'s> {
    nodes: Vec<ArenaNode>,
    attrs: Vec<ArenaAttr>,
    sym_spans: Vec<StrSpan>,
    sym_map: AHashMap<String, u32>,
    str_map: AHashMap<String, StrSpan>,
    strings: String,
    shared: Option<&'s StaticVdomTable>,
    keys: Vec<(u32, StrSpan)>,
    str_djust_ids: Vec<(u32, StrSpan)>,
    cached_htmls: Vec<(u32, StrSpan)>,
}

impl<'s> ArenaBuilder<'s> {
    fn new(shared: Option<&'s StaticVdomTable>, est_nodes: usize, est_attrs: usize) -> Self {
        Self {
            nodes: Vec::with_capacity(est_nodes),
            attrs: Vec::with_capacity(est_attrs),
            sym_spans: Vec::with_capacity(32),
            sym_map: AHashMap::with_capacity(32),
            str_map: AHashMap::with_capacity(est_nodes.min(256)),
            strings: String::with_capacity((est_nodes * 8).min(65536)),
            shared,
            keys: Vec::new(),
            str_djust_ids: Vec::new(),
            cached_htmls: Vec::new(),
        }
    }

    fn intern_str(&mut self, s: &str) -> StrSpan {
        if let Some(shared) = self.shared {
            if let Some(span) = shared.lookup(s) {
                return span;
            }
        }
        // Deduplicate strings up to 256 bytes so repeated values (tags, attr
        // names, classes, numbers, short text) are stored only once.
        if s.len() <= 256 {
            if let Some(&span) = self.str_map.get(s) {
                return span;
            }
        }
        let offset = self.strings.len() as u32;
        let len = s.len() as u32;
        self.strings.push_str(s);
        let span = StrSpan::new(offset, len);
        if s.len() <= 256 {
            self.str_map.insert(s.to_string(), span);
        }
        span
    }

    fn intern_sym(&mut self, s: &str) -> u32 {
        if let Some(&sym) = self.sym_map.get(s) {
            return sym;
        }
        let span = self.intern_str(s);
        let sym = self.sym_spans.len() as u32;
        self.sym_spans.push(span);
        self.sym_map.insert(s.to_string(), sym);
        sym
    }
}

impl VdomArena {
    /// Convert a [`VNode`] tree into a compact flat [`VdomArena`] with no
    /// external shared static table.
    pub fn from_vnode(root: &VNode) -> Self {
        Self::from_vnode_shared(root, None)
    }

    /// Convert a [`VNode`] tree into a compact flat [`VdomArena`], sharing
    /// static strings and static subtrees from `shared` when provided.
    pub fn from_vnode_shared(root: &VNode, shared: Option<Arc<StaticVdomTable>>) -> Self {
        let (est_nodes, est_attrs) = estimate_vnode_capacity(root, shared.as_deref());
        let mut builder = ArenaBuilder::new(shared.as_deref(), est_nodes, est_attrs);

        enum QueueItem<'a> {
            Node(&'a VNode),
            StaticStub { subtree_idx: u32, base_id: u32 },
        }

        let mut queue: Vec<QueueItem<'_>> = Vec::with_capacity(est_nodes);
        if let Some(table) = shared.as_deref() {
            if let Some((subtree_idx, base_id)) = table.find_matching_subtree(root) {
                queue.push(QueueItem::StaticStub {
                    subtree_idx,
                    base_id,
                });
            } else {
                queue.push(QueueItem::Node(root));
            }
        } else {
            queue.push(QueueItem::Node(root));
        }

        let mut cursor = 0usize;
        while cursor < queue.len() {
            match queue[cursor] {
                QueueItem::StaticStub {
                    subtree_idx,
                    base_id,
                } => {
                    builder.nodes.push(ArenaNode {
                        tag: 0,
                        first_child: subtree_idx,
                        child_count: 0,
                        attr_start: 0,
                        attr_len: 0,
                        flags: FLAG_STATIC_SUBTREE,
                        text_offset: 0,
                        text_len: 0,
                        djust_id_num: base_id,
                    });
                }
                QueueItem::Node(vnode) => {
                    let node_idx = cursor as u32;
                    let child_count = vnode.children.len() as u32;
                    let first_child = if child_count == 0 {
                        0
                    } else {
                        queue.len() as u32
                    };
                    if let Some(table) = shared.as_deref() {
                        for child in &vnode.children {
                            if let Some((subtree_idx, base_id)) = table.find_matching_subtree(child)
                            {
                                queue.push(QueueItem::StaticStub {
                                    subtree_idx,
                                    base_id,
                                });
                            } else {
                                queue.push(QueueItem::Node(child));
                            }
                        }
                    } else {
                        for child in &vnode.children {
                            queue.push(QueueItem::Node(child));
                        }
                    }

                    let mut flags = 0u16;
                    if vnode.is_text() {
                        flags |= FLAG_TEXT;
                    } else if vnode.is_comment() {
                        flags |= FLAG_COMMENT;
                    }

                    let tag = builder.intern_sym(&vnode.tag);

                    let (text_offset, text_len) = if let Some(ref text) = vnode.text {
                        flags |= FLAG_HAS_TEXT;
                        let span = builder.intern_str(text);
                        (span.offset, span.len)
                    } else {
                        (0, 0)
                    };

                    if let Some(ref key) = vnode.key {
                        flags |= FLAG_HAS_KEY;
                        let span = builder.intern_str(key);
                        builder.keys.push((node_idx, span));
                    }

                    if let Some(ref cached) = vnode.cached_html {
                        flags |= FLAG_HAS_CACHED_HTML;
                        let span = builder.intern_str(cached);
                        builder.cached_htmls.push((node_idx, span));
                    }

                    let mut djust_id_num = NO_DJUST_ID;
                    let mut elide_dj_id_attr = false;
                    if let Some(ref id) = vnode.djust_id {
                        if let Some(num) = canonical_base62_u32(id) {
                            flags |= FLAG_DJUST_ID_NUMERIC;
                            djust_id_num = num;
                            if vnode.attrs.get("dj-id").map(String::as_str) == Some(id.as_ref()) {
                                flags |= FLAG_HAS_DJ_ID_ATTR;
                                elide_dj_id_attr = true;
                            }
                        } else {
                            flags |= FLAG_DJUST_ID_STR;
                            let span = builder.intern_str(id);
                            builder.str_djust_ids.push((node_idx, span));
                        }
                    }

                    let attr_start = builder.attrs.len() as u32;
                    let mut attr_count = 0u16;
                    // `vnode.attrs` iterates in sorted key order.
                    for (k, v) in &vnode.attrs {
                        if elide_dj_id_attr && k == "dj-id" {
                            continue;
                        }
                        if attr_count == u16::MAX {
                            break;
                        }
                        let sym = builder.intern_sym(k);
                        let val_span = builder.intern_str(v);
                        builder.attrs.push(ArenaAttr {
                            key: sym,
                            val_offset: val_span.offset,
                            val_len: val_span.len,
                        });
                        attr_count += 1;
                    }

                    builder.nodes.push(ArenaNode {
                        tag,
                        first_child,
                        child_count,
                        attr_start,
                        attr_len: attr_count,
                        flags,
                        text_offset,
                        text_len,
                        djust_id_num,
                    });
                }
            }
            cursor += 1;
        }

        let ArenaBuilder {
            mut nodes,
            mut attrs,
            mut sym_spans,
            mut strings,
            mut keys,
            mut str_djust_ids,
            mut cached_htmls,
            ..
        } = builder;

        nodes.shrink_to_fit();
        attrs.shrink_to_fit();
        sym_spans.shrink_to_fit();
        strings.shrink_to_fit();
        keys.shrink_to_fit();
        str_djust_ids.shrink_to_fit();
        cached_htmls.shrink_to_fit();

        Self {
            nodes,
            attrs,
            sym_spans,
            strings,
            shared,
            keys,
            str_djust_ids,
            cached_htmls,
            dead_string_bytes: 0,
        }
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.nodes.is_empty()
    }

    #[inline]
    pub fn local_node_count(&self) -> usize {
        self.nodes.len()
    }

    #[inline]
    pub fn shared_table(&self) -> Option<&Arc<StaticVdomTable>> {
        self.shared.as_ref()
    }

    #[inline]
    pub fn root(&self) -> ArenaNodeRef<'_> {
        ArenaNodeRef {
            arena: self,
            idx: 0,
            id_delta: 0,
        }
        .resolve()
    }

    #[inline]
    pub(crate) fn sym_str(&self, sym: u32) -> &str {
        match self.sym_spans.get(sym as usize) {
            Some(&span) => self.span_str(span),
            None => "",
        }
    }

    #[inline]
    pub(crate) fn span_str(&self, span: StrSpan) -> &str {
        if span.is_shared() {
            if let Some(shared) = self.shared.as_deref() {
                if let Some(s) = shared.resolve_span(span) {
                    return s;
                }
            }
            return "";
        }
        let start = span.raw_offset();
        let end = start.saturating_add(span.byte_len());
        self.strings.get(start..end).unwrap_or("")
    }

    /// Reconstruct an owned [`VNode`] tree equal to the original input.
    pub fn to_vnode(&self) -> VNode {
        if self.nodes.is_empty() {
            return VNode::element("div");
        }
        self.root().to_vnode()
    }

    /// Serialize directly to HTML in an HTML document context.
    pub fn to_html(&self) -> String {
        if self.nodes.is_empty() {
            return String::new();
        }
        let root = self.root();
        root.to_html_in(Some(ChildContext::Html.child_namespace_tag(root.tag())))
    }

    /// Serialize directly to HTML with the given root namespace.
    pub fn to_html_in(&self, ns: Option<Namespace>) -> String {
        if self.nodes.is_empty() {
            return String::new();
        }
        self.root().to_html_in(ns)
    }

    /// Maximum decoded base62 `djust_id` in this tree (tight linear scan over
    /// `nodes`; O(1) per `FLAG_STATIC_SUBTREE` stub).
    pub fn max_djust_id(&self) -> Option<u64> {
        let mut max_so_far: Option<u64> = None;
        for (i, node) in self.nodes.iter().enumerate() {
            if (node.flags & FLAG_STATIC_SUBTREE) != 0 {
                if let Some(sub) = self
                    .shared
                    .as_deref()
                    .and_then(|s| s.subtrees.get(node.first_child as usize))
                {
                    if let Some(rel_max) = sub.max_rel_id {
                        let val = (node.djust_id_num as u64) + (rel_max as u64);
                        max_so_far = Some(max_so_far.map_or(val, |m| m.max(val)));
                    }
                }
            } else if (node.flags & FLAG_DJUST_ID_NUMERIC) != 0 {
                let val = node.djust_id_num as u64;
                max_so_far = Some(max_so_far.map_or(val, |m| m.max(val)));
            } else if (node.flags & FLAG_DJUST_ID_STR) != 0 {
                if let Some(span) = lookup_side_table(&self.str_djust_ids, i as u32) {
                    if let Some(val) = from_base62(self.span_str(span)) {
                        max_so_far = Some(max_so_far.map_or(val, |m| m.max(val)));
                    }
                }
            }
        }
        max_so_far
    }

    /// Resolve a child-index path from the root to an [`ArenaNodeRef`].
    pub fn node_at_path(&self, path: &[usize]) -> Option<ArenaNodeRef<'_>> {
        if self.nodes.is_empty() {
            return None;
        }
        let mut cur = self.root();
        for &idx in path {
            cur = cur.child(idx)?;
        }
        Some(cur)
    }

    /// Resolve a child-index path ONLY if it stays inside `self` (not inside a
    /// shared static subtree), returning its local `u32` index.
    fn local_index_at_path(&self, path: &[usize]) -> Option<u32> {
        if self.nodes.is_empty() {
            return None;
        }
        let mut idx = 0u32;
        for &step in path {
            let node = self.nodes.get(idx as usize)?;
            if (node.flags & FLAG_STATIC_SUBTREE) != 0 || step >= node.child_count as usize {
                return None;
            }
            idx = node.first_child + step as u32;
        }
        let node = self.nodes.get(idx as usize)?;
        if (node.flags & FLAG_STATIC_SUBTREE) != 0 {
            return None;
        }
        Some(idx)
    }

    /// Read `(text, djust_id)` of a text node at `path`.
    pub fn text_node_at(&self, path: &[usize]) -> Option<(&str, Cow<'_, str>)> {
        let node = self.node_at_path(path)?;
        if !node.is_text() {
            return None;
        }
        let text = node.text()?;
        let id = node.djust_id().unwrap_or(Cow::Borrowed(""));
        Some((text, id))
    }

    /// Update a text node's content in place (clears `cached_html` if present).
    /// Returns `false` if `path` does not resolve to a local text node (e.g.
    /// points into an immutable shared static subtree or non-text node), leaving
    /// the arena untouched.
    pub fn set_text_at_path(&mut self, path: &[usize], new_text: &str) -> bool {
        let Some(idx) = self.local_index_at_path(path) else {
            return false;
        };
        let Some(node) = self.nodes.get(idx as usize) else {
            return false;
        };
        if (node.flags & FLAG_TEXT) == 0 {
            return false;
        }
        let old_len = if (node.flags & FLAG_HAS_TEXT) != 0 && (node.text_offset & SHARED_BIT) == 0 {
            node.text_len as usize
        } else {
            0
        };
        // Check if `new_text` already exists in the shared static pool.
        let new_span = if let Some(span) = self.shared.as_deref().and_then(|s| s.lookup(new_text)) {
            span
        } else {
            let offset = self.strings.len();
            if offset > (OFFSET_MASK as usize) || new_text.len() > (u32::MAX as usize) {
                return false;
            }
            self.strings.push_str(new_text);
            StrSpan::new(offset as u32, new_text.len() as u32)
        };

        if let Some(node) = self.nodes.get_mut(idx as usize) {
            node.flags |= FLAG_HAS_TEXT;
            node.text_offset = new_span.offset;
            node.text_len = new_span.len;
            if (node.flags & FLAG_HAS_CACHED_HTML) != 0 {
                node.flags &= !FLAG_HAS_CACHED_HTML;
                if let Ok(pos) = self.cached_htmls.binary_search_by_key(&idx, |&(k, _)| k) {
                    self.cached_htmls.remove(pos);
                }
            }
        }
        self.dead_string_bytes = self.dead_string_bytes.saturating_add(old_len);
        if self.dead_string_bytes > 4096 && self.dead_string_bytes > self.strings.len() / 2 {
            self.compact_strings();
        }
        true
    }

    /// Clear `cached_html` on the node at `path` and every ancestor along it.
    pub(crate) fn clear_cached_html_on_path(&mut self, path: &[usize]) {
        if self.nodes.is_empty() || self.cached_htmls.is_empty() {
            return;
        }
        let mut idx = 0u32;
        for step in std::iter::once(None).chain(path.iter().copied().map(Some)) {
            if let Some(child_i) = step {
                let Some(node) = self.nodes.get(idx as usize) else {
                    return;
                };
                if (node.flags & FLAG_STATIC_SUBTREE) != 0 || child_i >= node.child_count as usize {
                    return;
                }
                idx = node.first_child + child_i as u32;
            }
            if let Some(node) = self.nodes.get_mut(idx as usize) {
                if (node.flags & FLAG_HAS_CACHED_HTML) != 0 {
                    node.flags &= !FLAG_HAS_CACHED_HTML;
                    if let Ok(pos) = self.cached_htmls.binary_search_by_key(&idx, |&(k, _)| k) {
                        self.cached_htmls.remove(pos);
                    }
                }
            }
        }
    }

    /// Check whether all given paths point to local mutable text nodes.
    pub fn all_mutable_text_nodes(&self, paths: &[Vec<usize>]) -> bool {
        paths.iter().all(|path| {
            self.local_index_at_path(path)
                .and_then(|idx| self.nodes.get(idx as usize))
                .is_some_and(|n| (n.flags & FLAG_TEXT) != 0)
        })
    }

    /// Rebuild `self.strings` containing only currently live non-shared spans
    /// so repeated in-place text edits never grow memory without bound.
    fn compact_strings(&mut self) {
        let mut new_strings =
            String::with_capacity(self.strings.len().saturating_sub(self.dead_string_bytes));
        let mut remap = |span: StrSpan, old: &str| -> StrSpan {
            if span.is_shared() {
                return span;
            }
            let start = span.raw_offset();
            let end = start.saturating_add(span.byte_len());
            let s = old.get(start..end).unwrap_or("");
            let new_off = new_strings.len() as u32;
            new_strings.push_str(s);
            StrSpan::new(new_off, s.len() as u32)
        };
        for span in &mut self.sym_spans {
            *span = remap(*span, &self.strings);
        }
        for node in &mut self.nodes {
            if (node.flags & FLAG_HAS_TEXT) != 0 && (node.flags & FLAG_STATIC_SUBTREE) == 0 {
                let s = remap(StrSpan::new(node.text_offset, node.text_len), &self.strings);
                node.text_offset = s.offset;
                node.text_len = s.len;
            }
        }
        for attr in &mut self.attrs {
            let s = remap(StrSpan::new(attr.val_offset, attr.val_len), &self.strings);
            attr.val_offset = s.offset;
            attr.val_len = s.len;
        }
        for (_, span) in &mut self.keys {
            *span = remap(*span, &self.strings);
        }
        for (_, span) in &mut self.str_djust_ids {
            *span = remap(*span, &self.strings);
        }
        for (_, span) in &mut self.cached_htmls {
            *span = remap(*span, &self.strings);
        }
        new_strings.shrink_to_fit();
        self.strings = new_strings;
        self.dead_string_bytes = 0;
    }

    /// Replace the subtree at `path` with `replacement` (used by scoped
    /// component/island updates). Rebuilds the compact arena cleanly so there
    /// are no orphaned nodes and preserves `self.shared`.
    pub fn replace_subtree_at_path(&mut self, path: &[usize], replacement: &VNode) -> bool {
        if self.node_at_path(path).is_none() {
            return false;
        }
        let mut full = self.to_vnode();
        let mut target = &mut full;
        for &idx in path {
            let Some(next) = target.children.get_mut(idx) else {
                return false;
            };
            target = next;
        }
        *target = replacement.clone();
        *self = Self::from_vnode_shared(&full, self.shared.clone());
        true
    }

    /// Document-order child-index paths of every element where `attr(key) == value`.
    pub fn find_paths_by_attr(&self, key: &str, value: &str) -> Vec<Vec<usize>> {
        fn walk(
            node: ArenaNodeRef<'_>,
            key: &str,
            value: &str,
            path: &mut Vec<usize>,
            out: &mut Vec<Vec<usize>>,
        ) {
            if node.attr_eq(key, value) {
                out.push(path.clone());
            }
            let children = node.children();
            for i in 0..children.len() {
                if let Some(child) = children.get(i) {
                    path.push(i);
                    walk(child, key, value, path, out);
                    path.pop();
                }
            }
        }
        let mut out = Vec::new();
        if !self.nodes.is_empty() {
            walk(self.root(), key, value, &mut Vec::new(), &mut out);
        }
        out
    }

    /// Namespace of the element at `path` under a root in `root_ns`.
    pub fn namespace_at_path(&self, root_ns: Namespace, path: &[usize]) -> Option<Namespace> {
        if self.nodes.is_empty() {
            return None;
        }
        let mut node = self.root();
        let mut ns = root_ns;
        for &index in path {
            let child = node.child(index)?;
            let enc = node.attr("encoding");
            ns = ns
                .children_of_tag(node.tag(), enc.as_deref())
                .child_namespace_tag(child.tag());
            node = child;
        }
        (!node.is_text() && !node.is_comment()).then_some(ns)
    }

    /// Construct a `Patch::SetText` targeting `path` under this arena, populating
    /// `parent_d` and `index` (#4001) directly from the arena.
    pub fn set_text_patch(&self, path: Vec<usize>, d: Option<String>, text: String) -> Patch {
        let (parent_d, index) = match path.split_last() {
            Some((&last, parent_path)) => match self
                .node_at_path(parent_path)
                .and_then(|parent| parent.djust_id())
            {
                Some(pid) => (Some(pid.into_owned()), Some(last)),
                None => (None, None),
            },
            None => (None, None),
        };
        Patch::SetText {
            path,
            d,
            text,
            parent_d,
            index,
        }
    }

    /// Collect all non-empty text nodes in document order: `(path, text, djust_id)`,
    /// matching `scan_html_text_runs` (#2999: excludes whitespace-only text nodes
    /// outside `pre`/`code`/`textarea`/`script`/`style`, and excludes comment nodes).
    pub fn collect_text_nodes(&self, out: &mut Vec<(Vec<usize>, String, String)>) {
        fn walk(
            node: ArenaNodeRef<'_>,
            path: &mut Vec<usize>,
            out: &mut Vec<(Vec<usize>, String, String)>,
        ) {
            let preserving_parent =
                matches!(node.tag(), "pre" | "code" | "textarea" | "script" | "style");
            let children = node.children();
            for i in 0..children.len() {
                if let Some(child) = children.get(i) {
                    path.push(i);
                    if child.is_text() {
                        if let Some(text) = child.text() {
                            if preserving_parent
                                || !djust_base::html_whitespace::is_html_whitespace_only(text)
                            {
                                let id = child.djust_id().map(Cow::into_owned).unwrap_or_default();
                                out.push((path.clone(), text.to_string(), id));
                            }
                        }
                    } else if !child.is_comment() {
                        walk(child, path, out);
                    }
                    path.pop();
                }
            }
        }
        if !self.nodes.is_empty() {
            walk(self.root(), &mut Vec::new(), out);
        }
    }

    /// Deterministic accounting of owned heap bytes for `retained_bytes()` (#3998 / #4527).
    ///
    /// Reports total logical node counts (`nodes` / `text_nodes`, including
    /// nodes inside shared static subtrees) and strictly per-view owned bytes
    /// (shared `StaticVdomTable` bytes are counted once at the template level
    /// and never charged to each socket).
    pub fn retained_bytes(&self) -> TreeBytes {
        let mut logical_nodes = 0usize;
        let mut logical_text_nodes = 0usize;
        for node in &self.nodes {
            if (node.flags & FLAG_STATIC_SUBTREE) != 0 {
                if let Some(sub) = self
                    .shared
                    .as_deref()
                    .and_then(|s| s.subtrees.get(node.first_child as usize))
                {
                    logical_nodes += sub.node_count;
                    logical_text_nodes += sub.text_node_count;
                    continue;
                }
            }
            logical_nodes += 1;
            if (node.flags & (FLAG_TEXT | FLAG_COMMENT)) != 0 {
                logical_text_nodes += 1;
            }
        }

        let node_structs = size_of::<Self>() + self.nodes.capacity() * size_of::<ArenaNode>();
        let tags = self.sym_spans.capacity() * size_of::<StrSpan>();
        let attrs = self.attrs.capacity() * size_of::<ArenaAttr>();
        let text = self.strings.capacity();
        let ids =
            (self.keys.capacity() + self.str_djust_ids.capacity() + self.cached_htmls.capacity())
                * size_of::<(u32, StrSpan)>();

        TreeBytes {
            nodes: logical_nodes,
            text_nodes: logical_text_nodes,
            node_structs,
            tags,
            attrs,
            text,
            ids,
        }
    }

    /// Pack this contiguous arena into a compact versioned binary buffer for
    /// idle-page sleep (`sleep_idle_pages_after`).
    ///
    /// Because nodes are stored in BFS order with contiguous children and
    /// cumulative attribute offsets, `first_child` and `attr_start` are omitted
    /// and reconstructed deterministically on unpack, numeric `djust_id`s are
    /// zigzag delta-encoded, and shared static subtrees/strings remain compact
    /// references without duplicating static template bytes.
    pub fn pack(&self) -> Vec<u8> {
        let est = 16 + self.nodes.len() * 5 + self.attrs.len() * 4 + self.strings.len();
        let mut out = Vec::with_capacity(est);
        out.extend_from_slice(PACK_MAGIC);
        out.push(PACK_VERSION);
        let has_shared = self.shared.is_some();
        out.push(u8::from(has_shared));

        write_varint(&mut out, self.sym_spans.len() as u64);
        for &span in &self.sym_spans {
            write_span(&mut out, span);
        }

        write_varint(&mut out, self.strings.len() as u64);
        out.extend_from_slice(self.strings.as_bytes());

        write_varint(&mut out, self.nodes.len() as u64);
        let mut prev_id: i64 = 0;
        for node in &self.nodes {
            write_varint(&mut out, node.flags as u64);
            if (node.flags & FLAG_STATIC_SUBTREE) != 0 {
                write_varint(&mut out, node.first_child as u64);
                let delta = (node.djust_id_num as i64) - prev_id;
                write_zigzag(&mut out, delta);
                prev_id = node.djust_id_num as i64;
            } else {
                write_varint(&mut out, node.tag as u64);
                write_varint(&mut out, node.child_count as u64);
                write_varint(&mut out, node.attr_len as u64);
                if (node.flags & FLAG_HAS_TEXT) != 0 {
                    write_span(&mut out, StrSpan::new(node.text_offset, node.text_len));
                }
                if (node.flags & FLAG_DJUST_ID_NUMERIC) != 0 {
                    let delta = (node.djust_id_num as i64) - prev_id;
                    write_zigzag(&mut out, delta);
                    prev_id = node.djust_id_num as i64;
                }
            }
        }

        write_varint(&mut out, self.attrs.len() as u64);
        for attr in &self.attrs {
            write_varint(&mut out, attr.key as u64);
            write_span(&mut out, StrSpan::new(attr.val_offset, attr.val_len));
        }

        write_side_table(&mut out, &self.keys);
        write_side_table(&mut out, &self.str_djust_ids);
        write_side_table(&mut out, &self.cached_htmls);

        out.shrink_to_fit();
        out
    }

    /// Unpack a binary buffer produced by [`VdomArena::pack`], reattaching the
    /// template's `shared` static table. Returns `None` on invalid/truncated
    /// bytes or missing/incompatible shared table (never panics).
    pub fn unpack(bytes: &[u8], shared: Option<Arc<StaticVdomTable>>) -> Option<Self> {
        if bytes.len() < 6 || &bytes[0..4] != PACK_MAGIC || bytes[4] != PACK_VERSION {
            return None;
        }
        let header_has_shared = (bytes[5] & 1) != 0;
        let mut cursor = &bytes[6..];

        let sym_count = usize::try_from(read_varint(&mut cursor)?).ok()?;
        let mut sym_spans = Vec::with_capacity(sym_count.min(4096));
        for _ in 0..sym_count {
            sym_spans.push(read_span(&mut cursor)?);
        }

        let strings_len = usize::try_from(read_varint(&mut cursor)?).ok()?;
        if cursor.len() < strings_len {
            return None;
        }
        let strings = std::str::from_utf8(&cursor[..strings_len])
            .ok()?
            .to_string();
        cursor = &cursor[strings_len..];

        let node_count = usize::try_from(read_varint(&mut cursor)?).ok()?;
        let mut nodes = Vec::with_capacity(node_count.min(65536));
        let mut next_child: u32 = 1;
        let mut attr_cursor: u32 = 0;
        let mut prev_id: i64 = 0;

        for _ in 0..node_count {
            let flags = u16::try_from(read_varint(&mut cursor)?).ok()?;
            if (flags & FLAG_STATIC_SUBTREE) != 0 {
                let subtree_idx = u32::try_from(read_varint(&mut cursor)?).ok()?;
                let delta = read_zigzag(&mut cursor)?;
                let id_val = u32::try_from(prev_id.checked_add(delta)?).ok()?;
                prev_id = id_val as i64;
                // Validate subtree index against attached shared table.
                let table = shared.as_deref()?;
                if (subtree_idx as usize) >= table.subtrees.len() {
                    return None;
                }
                nodes.push(ArenaNode {
                    tag: 0,
                    first_child: subtree_idx,
                    child_count: 0,
                    attr_start: 0,
                    attr_len: 0,
                    flags,
                    text_offset: 0,
                    text_len: 0,
                    djust_id_num: id_val,
                });
            } else {
                let tag = u32::try_from(read_varint(&mut cursor)?).ok()?;
                if (tag as usize) >= sym_spans.len() {
                    return None;
                }
                let child_count = u32::try_from(read_varint(&mut cursor)?).ok()?;
                let attr_len = u16::try_from(read_varint(&mut cursor)?).ok()?;
                let first_child = if child_count == 0 {
                    0
                } else {
                    let fc = next_child;
                    next_child = next_child.checked_add(child_count)?;
                    fc
                };
                let attr_start = attr_cursor;
                attr_cursor = attr_cursor.checked_add(attr_len as u32)?;

                let (text_offset, text_len) = if (flags & FLAG_HAS_TEXT) != 0 {
                    let sp = read_span(&mut cursor)?;
                    (sp.offset, sp.len)
                } else {
                    (0, 0)
                };

                let djust_id_num = if (flags & FLAG_DJUST_ID_NUMERIC) != 0 {
                    let delta = read_zigzag(&mut cursor)?;
                    let id_val = u32::try_from(prev_id.checked_add(delta)?).ok()?;
                    prev_id = id_val as i64;
                    id_val
                } else {
                    NO_DJUST_ID
                };

                nodes.push(ArenaNode {
                    tag,
                    first_child,
                    child_count,
                    attr_start,
                    attr_len,
                    flags,
                    text_offset,
                    text_len,
                    djust_id_num,
                });
            }
        }

        if (next_child as usize) > nodes.len() && !nodes.is_empty() {
            return None;
        }

        let attr_count = usize::try_from(read_varint(&mut cursor)?).ok()?;
        if (attr_cursor as usize) != attr_count {
            return None;
        }
        let mut attrs = Vec::with_capacity(attr_count.min(65536));
        for _ in 0..attr_count {
            let key = u32::try_from(read_varint(&mut cursor)?).ok()?;
            if (key as usize) >= sym_spans.len() {
                return None;
            }
            let sp = read_span(&mut cursor)?;
            attrs.push(ArenaAttr {
                key,
                val_offset: sp.offset,
                val_len: sp.len,
            });
        }

        let mut keys = read_side_table(&mut cursor)?;
        let mut str_djust_ids = read_side_table(&mut cursor)?;
        let mut cached_htmls = read_side_table(&mut cursor)?;

        if !cursor.is_empty() {
            return None;
        }

        // Validate every span falls in bounds of either `strings` or `shared`.
        let valid_span = |sp: StrSpan| -> bool {
            if sp.is_shared() {
                shared.as_deref().and_then(|s| s.resolve_span(sp)).is_some()
            } else {
                let start = sp.raw_offset();
                start
                    .checked_add(sp.byte_len())
                    .and_then(|end| strings.get(start..end))
                    .is_some()
            }
        };
        if header_has_shared && shared.is_none() {
            // Only fail if a span actually references shared memory.
            if sym_spans.iter().any(|s| s.is_shared())
                || attrs.iter().any(|a| (a.val_offset & SHARED_BIT) != 0)
                || nodes
                    .iter()
                    .any(|n| (n.flags & FLAG_HAS_TEXT) != 0 && (n.text_offset & SHARED_BIT) != 0)
            {
                return None;
            }
        }
        if !sym_spans.iter().all(|&s| valid_span(s)) {
            return None;
        }
        for n in &nodes {
            if (n.flags & FLAG_HAS_TEXT) != 0
                && !valid_span(StrSpan::new(n.text_offset, n.text_len))
            {
                return None;
            }
        }
        for a in &attrs {
            if !valid_span(StrSpan::new(a.val_offset, a.val_len)) {
                return None;
            }
        }
        if !keys.iter().all(|&(_, s)| valid_span(s))
            || !str_djust_ids.iter().all(|&(_, s)| valid_span(s))
            || !cached_htmls.iter().all(|&(_, s)| valid_span(s))
        {
            return None;
        }

        nodes.shrink_to_fit();
        attrs.shrink_to_fit();
        sym_spans.shrink_to_fit();
        keys.shrink_to_fit();
        str_djust_ids.shrink_to_fit();
        cached_htmls.shrink_to_fit();

        Some(Self {
            nodes,
            attrs,
            sym_spans,
            strings,
            shared,
            keys,
            str_djust_ids,
            cached_htmls,
            dead_string_bytes: 0,
        })
    }
}

// ============================================================================
// Helpers: canonical base62, side tables, structural hashing, static scanning
// ============================================================================

#[inline]
fn canonical_base62_u32(s: &str) -> Option<u32> {
    if s.is_empty() || (s.len() > 1 && s.starts_with('0')) {
        return None;
    }
    let val = from_base62(s)?;
    let num = u32::try_from(val).ok()?;
    if num == NO_DJUST_ID {
        return None;
    }
    Some(num)
}

#[inline]
fn lookup_side_table(table: &[(u32, StrSpan)], node_idx: u32) -> Option<StrSpan> {
    let pos = table.binary_search_by_key(&node_idx, |&(k, _)| k).ok()?;
    Some(table[pos].1)
}

fn count_vnode_nodes(node: &VNode) -> (usize, usize) {
    let mut nodes = 1usize;
    let mut text_nodes = usize::from(node.is_text() || node.is_comment());
    for child in &node.children {
        let (cn, ct) = count_vnode_nodes(child);
        nodes += cn;
        text_nodes += ct;
    }
    (nodes, text_nodes)
}

fn estimate_vnode_capacity(root: &VNode, shared: Option<&StaticVdomTable>) -> (usize, usize) {
    let mut nodes = 0usize;
    let mut attrs = 0usize;
    let mut stack = vec![root];
    while let Some(n) = stack.pop() {
        nodes += 1;
        if let Some(table) = shared {
            if table.find_matching_subtree(n).is_some() {
                continue;
            }
        }
        attrs += n.attrs.len();
        for child in &n.children {
            stack.push(child);
        }
    }
    (nodes, attrs)
}

fn intern_vnode_strings(node: &VNode, table: &mut StaticVdomTable) {
    table.intern(&node.tag);
    if let Some(ref t) = node.text {
        table.intern(t);
    }
    if let Some(ref k) = node.key {
        table.intern(k);
    }
    for (k, v) in &node.attrs {
        if k != "dj-id" {
            table.intern(k);
            table.intern(v);
        }
    }
    for child in &node.children {
        intern_vnode_strings(child, table);
    }
}

fn structural_hash_vnode(node: &VNode) -> u64 {
    let mut hasher = ahash::AHasher::default();
    hash_vnode_into(node, &mut hasher);
    hasher.finish()
}

fn hash_vnode_into(node: &VNode, hasher: &mut impl Hasher) {
    node.tag.hash(hasher);
    node.text.hash(hasher);
    node.key.hash(hasher);
    let mut attr_count = 0usize;
    for (k, v) in &node.attrs {
        if k == "dj-id" {
            continue;
        }
        k.hash(hasher);
        v.hash(hasher);
        attr_count += 1;
    }
    attr_count.hash(hasher);
    node.children.len().hash(hasher);
    for child in &node.children {
        hash_vnode_into(child, hasher);
    }
}

fn is_subtree_static_shareable(node: &VNode) -> bool {
    if node.cached_html.is_some() || node.key.is_some() {
        return false;
    }
    if matches!(
        node.tag.as_str(),
        "svg"
            | "math"
            | "script"
            | "style"
            | "textarea"
            | "title"
            | "template"
            | "noscript"
            | "xmp"
    ) {
        return false;
    }
    for (k, _) in &node.attrs {
        if matches!(
            k.as_str(),
            "dj-update"
                | "dj-virtual"
                | "dj-root"
                | "dj-view"
                | "data-component-id"
                | "data-island-id"
        ) {
            return false;
        }
    }
    if node.is_comment() {
        if let Some(t) = node.text.as_deref() {
            let trimmed = t.trim();
            if trimmed.starts_with("dj-if") || trimmed == "/dj-if" {
                return false;
            }
        }
    }
    node.children.iter().all(is_subtree_static_shareable)
}

/// Lockstep verification that `vnode` is bit-for-bit equal to `subtree.arena`
/// when every element `djust_id` in `subtree.arena` is shifted by `base_id`.
fn matches_static_subtree(vnode: &VNode, subtree: &StaticSubtree, base_id: u32) -> bool {
    fn walk(vnode: &VNode, aref: ArenaNodeRef<'_>, base_id: u32) -> bool {
        if vnode.cached_html.is_some() || aref.cached_html().is_some() {
            return false;
        }
        if vnode.tag != aref.tag()
            || vnode.text.as_deref() != aref.text()
            || vnode.key.as_deref() != aref.key()
            || vnode.children.len() != aref.child_count()
        {
            return false;
        }
        // Check `djust_id` and `dj-id` attribute shift.
        let raw = aref.raw_node();
        if (raw.flags & FLAG_DJUST_ID_NUMERIC) != 0 {
            let Some(expected_id) = raw.djust_id_num.checked_add(base_id) else {
                return false;
            };
            let Some(actual_id) = vnode.djust_id.as_deref().and_then(canonical_base62_u32) else {
                return false;
            };
            if actual_id != expected_id {
                return false;
            }
            let vnode_has_dj_id =
                vnode.attrs.get("dj-id").map(String::as_str) == vnode.djust_id.as_deref();
            if vnode_has_dj_id != aref.has_elided_dj_id_attr() {
                return false;
            }
        } else if (raw.flags & FLAG_DJUST_ID_STR) != 0 || vnode.djust_id.is_some() {
            return false;
        }

        // Compare all non-`dj-id` attributes (both sides are sorted by key).
        let a_raw = aref.raw_attrs();
        let mut ai = 0usize;
        for (vk, vv) in &vnode.attrs {
            if vk == "dj-id" && aref.has_elided_dj_id_attr() {
                continue;
            }
            let Some(&aa) = a_raw.get(ai) else {
                return false;
            };
            let ak = aref.arena.sym_str(aa.key);
            let av = aref.arena.span_str(StrSpan::new(aa.val_offset, aa.val_len));
            if vk.as_str() != ak || vv.as_str() != av {
                return false;
            }
            ai += 1;
        }
        if ai != a_raw.len() {
            return false;
        }

        let children = aref.children();
        for (i, vc) in vnode.children.iter().enumerate() {
            let Some(ac) = children.get(i) else {
                return false;
            };
            if !walk(vc, ac, base_id) {
                return false;
            }
        }
        true
    }

    if subtree.arena.nodes.is_empty() {
        return false;
    }
    walk(vnode, subtree.arena.root(), base_id)
}

fn contains_unsafe_static_marker(s: &str) -> bool {
    let lower = s.to_ascii_lowercase();
    [
        "<svg",
        "<math",
        "<script",
        "<style",
        "<textarea",
        "<title",
        "<template",
        "<noscript",
        "<xmp",
        "dj-update",
        "dj-virtual",
        "dj-root",
        "dj-view",
        "data-component-id",
        "data-island-id",
        "dj-if",
    ]
    .iter()
    .any(|m| lower.contains(m))
}

/// Scan a static template HTML chunk for self-contained balanced top-level
/// elements (`<tag ...>...</tag>`) of at least [`MIN_STATIC_SUBTREE_BYTES`].
///
/// Leading closing tags (e.g. `</p>` closing an element opened before an
/// earlier `{{ var }}`) and trailing unclosed opening tags (e.g. `<i>` opened
/// before the next `{{ var }}`) are safely ignored.
fn extract_balanced_static_elements(chunk: &str) -> Vec<&str> {
    let bytes = chunk.as_bytes();
    let len = bytes.len();
    let mut out = Vec::new();
    let mut stack: Vec<&str> = Vec::new();
    let mut root_start: Option<usize> = None;
    let mut i = 0usize;

    while i < len {
        if bytes[i] != b'<' {
            i += 1;
            continue;
        }
        // HTML comment <!-- ... -->
        if bytes[i..].starts_with(b"<!--") {
            if let Some(rel_end) = chunk[i + 4..].find("-->") {
                i = i + 4 + rel_end + 3;
                continue;
            } else {
                break;
            }
        }
        // Skip <!DOCTYPE ...> or <?...?>
        if bytes.get(i + 1).is_some_and(|&b| b == b'!' || b == b'?') {
            if let Some(rel_end) = chunk[i + 2..].find('>') {
                i = i + 2 + rel_end + 1;
                continue;
            } else {
                break;
            }
        }
        // Closing tag </name>
        if bytes.get(i + 1) == Some(&b'/') {
            let name_start = i + 2;
            let mut name_end = name_start;
            while name_end < len && is_tag_name_byte(bytes[name_end]) {
                name_end += 1;
            }
            let Some(rel_gt) = chunk[name_end..].find('>') else {
                break;
            };
            let tag_end = name_end + rel_gt + 1;
            let name = &chunk[name_start..name_end];
            if !stack.is_empty() {
                if let Some(top) = stack.last() {
                    if top.eq_ignore_ascii_case(name) {
                        stack.pop();
                        if stack.is_empty() {
                            if let Some(start) = root_start.take() {
                                let slice = &chunk[start..tag_end];
                                if slice.len() >= MIN_STATIC_SUBTREE_BYTES {
                                    out.push(slice);
                                }
                            }
                        }
                    } else {
                        // Mismatched tag nesting — reset to stay conservative.
                        stack.clear();
                        root_start = None;
                    }
                }
            }
            i = tag_end;
            continue;
        }
        // Opening tag <name ...>
        let name_start = i + 1;
        let mut name_end = name_start;
        while name_end < len && is_tag_name_byte(bytes[name_end]) {
            name_end += 1;
        }
        if name_end == name_start {
            i += 1;
            continue;
        }
        let name = &chunk[name_start..name_end];
        let Some((tag_end, self_closing)) = find_tag_end(bytes, name_end) else {
            break;
        };
        let is_void = self_closing || VOID_ELEMENTS.iter().any(|v| v.eq_ignore_ascii_case(name));
        if is_void {
            if stack.is_empty() {
                // Standalone void element at depth 0 is too small/simple; skip.
            }
        } else {
            if stack.is_empty() {
                root_start = Some(i);
            }
            stack.push(name);
        }
        i = tag_end;
    }

    out
}

#[inline]
fn is_tag_name_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'-' || b == b'_' || b == b':'
}

fn find_tag_end(bytes: &[u8], mut i: usize) -> Option<(usize, bool)> {
    let len = bytes.len();
    let mut quote: Option<u8> = None;
    while i < len {
        let b = bytes[i];
        match quote {
            Some(q) => {
                if b == q {
                    quote = None;
                }
            }
            None => {
                if b == b'"' || b == b'\'' {
                    quote = Some(b);
                } else if b == b'>' {
                    let self_closing = i > 0 && bytes[i - 1] == b'/';
                    return Some((i + 1, self_closing));
                }
            }
        }
        i += 1;
    }
    None
}

/// Harvest static double-quoted attribute values and plain text runs from a
/// static template chunk into `table` so even partial chunks around dynamic
/// slots share their static strings.
fn harvest_static_strings(chunk: &str, table: &mut StaticVdomTable) {
    let bytes = chunk.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    while i < len {
        if bytes[i] == b'<' {
            // Skip comment
            if bytes[i..].starts_with(b"<!--") {
                if let Some(rel) = chunk[i + 4..].find("-->") {
                    let comment = &chunk[i + 4..i + 4 + rel];
                    if !comment.is_empty() && comment.len() <= 512 {
                        table.intern(comment);
                    }
                    i = i + 4 + rel + 3;
                    continue;
                } else {
                    break;
                }
            }
            // Scan inside tag for quoted attribute values.
            let mut j = i + 1;
            let mut quote: Option<(u8, usize)> = None;
            while j < len {
                let b = bytes[j];
                match quote {
                    Some((q, start)) => {
                        if b == q {
                            let val = &chunk[start..j];
                            if !val.is_empty() && val.len() <= 256 && !val.contains('&') {
                                table.intern(val);
                            }
                            quote = None;
                        }
                    }
                    None => {
                        if b == b'"' || b == b'\'' {
                            quote = Some((b, j + 1));
                        } else if b == b'>' {
                            j += 1;
                            break;
                        }
                    }
                }
                j += 1;
            }
            i = j;
        } else {
            let start = i;
            while i < len && bytes[i] != b'<' {
                i += 1;
            }
            let text = &chunk[start..i];
            if !text.is_empty()
                && text.len() <= 512
                && !text.contains('&')
                && !text.chars().all(|c| c.is_ascii_whitespace())
            {
                table.intern(text);
            }
        }
    }
}

// ============================================================================
// Binary varint / zigzag / span encoding for VdomArena::pack / unpack
// ============================================================================

#[inline]
fn write_varint(out: &mut Vec<u8>, mut v: u64) {
    while v >= 0x80 {
        out.push(((v as u8) & 0x7F) | 0x80);
        v >>= 7;
    }
    out.push(v as u8);
}

#[inline]
fn read_varint(cursor: &mut &[u8]) -> Option<u64> {
    let mut result = 0u64;
    let mut shift = 0u32;
    loop {
        let (&b, rest) = cursor.split_first()?;
        *cursor = rest;
        if shift >= 64 {
            return None;
        }
        result |= ((b & 0x7F) as u64) << shift;
        if (b & 0x80) == 0 {
            return Some(result);
        }
        shift += 7;
    }
}

#[inline]
fn write_zigzag(out: &mut Vec<u8>, v: i64) {
    let encoded = ((v << 1) ^ (v >> 63)) as u64;
    write_varint(out, encoded);
}

#[inline]
fn read_zigzag(cursor: &mut &[u8]) -> Option<i64> {
    let v = read_varint(cursor)?;
    Some(((v >> 1) as i64) ^ (-((v & 1) as i64)))
}

#[inline]
fn write_span(out: &mut Vec<u8>, span: StrSpan) {
    // Encode shared flag in bit 0 so varints stay small (1-2 bytes).
    let packed_offset = ((span.raw_offset() as u64) << 1) | u64::from(span.is_shared());
    write_varint(out, packed_offset);
    write_varint(out, span.len as u64);
}

#[inline]
fn read_span(cursor: &mut &[u8]) -> Option<StrSpan> {
    let packed_offset = read_varint(cursor)?;
    let is_shared = (packed_offset & 1) != 0;
    let raw_offset = u32::try_from(packed_offset >> 1).ok()?;
    if (raw_offset & SHARED_BIT) != 0 {
        return None;
    }
    let len = u32::try_from(read_varint(cursor)?).ok()?;
    let offset = if is_shared {
        raw_offset | SHARED_BIT
    } else {
        raw_offset
    };
    Some(StrSpan::new(offset, len))
}

fn write_side_table(out: &mut Vec<u8>, entries: &[(u32, StrSpan)]) {
    write_varint(out, entries.len() as u64);
    let mut prev_idx = 0u32;
    for &(idx, span) in entries {
        write_varint(out, idx.saturating_sub(prev_idx) as u64);
        prev_idx = idx;
        write_span(out, span);
    }
}

fn read_side_table(cursor: &mut &[u8]) -> Option<Vec<(u32, StrSpan)>> {
    let len = usize::try_from(read_varint(cursor)?).ok()?;
    let mut out = Vec::with_capacity(len.min(4096));
    let mut prev_idx = 0u32;
    for _ in 0..len {
        let delta = u32::try_from(read_varint(cursor)?).ok()?;
        let idx = prev_idx.checked_add(delta)?;
        prev_idx = idx;
        let span = read_span(cursor)?;
        out.push((idx, span));
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{parse_html, parse_html_with_namespace};

    #[test]
    fn arena_node_is_32_bytes_and_attr_is_12_bytes() {
        assert_eq!(size_of::<ArenaNode>(), 32);
        assert_eq!(size_of::<ArenaAttr>(), 12);
        assert_eq!(size_of::<StrSpan>(), 8);
    }

    #[test]
    fn round_trip_preserves_vnode_and_html_exactly() {
        let html = r#"<div dj-root id="main" class="wrap"><h1>Hello &amp; world</h1><!--note--><table><tr id="r0" dj-key="k0"><td>alpha</td><td>0</td></tr><tr id="r1" dj-key="k1"><td>beta</td><td>1</td></tr></table><img src="/a.png" alt="pic" /><svg><style>a &lt; b</style></svg></div>"#;
        let (vnode, ns) = parse_html_with_namespace(html).expect("parse");
        let arena = VdomArena::from_vnode(&vnode);
        assert_eq!(arena.to_vnode(), vnode);
        assert_eq!(arena.to_html_in(Some(ns)), vnode.to_html_in(Some(ns)));
        assert_eq!(arena.max_djust_id(), crate::max_djust_id_in(&vnode));
    }

    #[test]
    fn static_vdom_table_shares_static_subtrees_and_preserves_equality() {
        let block = r#"<section class="card card--wide" data-kind="article"><h2 class="card__title">Quarterly figures</h2><p class="card__lead">Revenue rose by four percent.</p><ul><li><a href="/a" class="link">Summary</a></li><li><a href="/b" class="link">Detail</a></li></ul></section>"#;
        let chunk = format!("</p>{}{}<i>", block, block);
        let shared =
            StaticVdomTable::from_static_chunks(&["<div dj-root><p>Count: ", &chunk, "</i></div>"]);
        assert_eq!(shared.subtree_count(), 1);

        let html = format!(
            "<div dj-root><p>Count: 42</p>{}{}<i>hello</i></div>",
            block, block
        );
        let (vnode, ns) = parse_html_with_namespace(&html).expect("parse");
        let arena = VdomArena::from_vnode_shared(&vnode, Some(shared.clone()));

        // Full logical round-trip and HTML parity
        assert_eq!(arena.to_vnode(), vnode);
        assert_eq!(arena.to_html_in(Some(ns)), vnode.to_html_in(Some(ns)));
        assert_eq!(arena.max_djust_id(), crate::max_djust_id_in(&vnode));

        // Both `<section>` blocks collapsed to 32-byte stubs instead of duplicating nodes
        let vnode_bytes = vnode.retained_bytes();
        let arena_bytes = arena.retained_bytes();
        assert_eq!(arena_bytes.nodes, vnode_bytes.nodes);
        assert_eq!(arena_bytes.text_nodes, vnode_bytes.text_nodes);
        assert!(
            arena_bytes.total() * 5 < vnode_bytes.total(),
            "arena {} should be >5x smaller than VNode {}",
            arena_bytes.total(),
            vnode_bytes.total()
        );
    }

    #[test]
    fn pack_and_unpack_round_trip_with_and_without_shared_table() {
        let block = r#"<section class="card"><h2 class="title">Static block</h2><p>Body copy here with enough length to share.</p></section>"#;
        let html = format!("<div dj-root><p>v1</p>{}{}</div>", block, block);
        let vnode = parse_html(&html).expect("parse");

        // Without shared table
        let arena = VdomArena::from_vnode(&vnode);
        let packed = arena.pack();
        let unpacked = VdomArena::unpack(&packed, None).expect("unpack");
        assert_eq!(unpacked, arena);
        assert_eq!(unpacked.to_vnode(), vnode);

        // With shared table
        let shared = StaticVdomTable::from_static_chunks(&[
            "<div dj-root><p>",
            &format!("</p>{}{}</div>", block, block),
        ]);
        let shared_arena = VdomArena::from_vnode_shared(&vnode, Some(shared.clone()));
        let shared_packed = shared_arena.pack();
        assert!(shared_packed.len() < packed.len());
        let shared_unpacked =
            VdomArena::unpack(&shared_packed, Some(shared)).expect("unpack shared");
        assert_eq!(shared_unpacked, shared_arena);
        assert_eq!(shared_unpacked.to_vnode(), vnode);

        // Truncated or malformed bytes safely return None without panicking.
        assert!(VdomArena::unpack(&[], None).is_none());
        assert!(VdomArena::unpack(&packed[..packed.len() / 2], None).is_none());
        assert!(VdomArena::unpack(&shared_packed, None).is_none());
    }

    #[test]
    fn in_place_text_update_and_compaction() {
        let vnode = parse_html("<div dj-root><p>initial</p></div>").expect("parse");
        let mut arena = VdomArena::from_vnode(&vnode);
        for i in 0..2000 {
            let s = format!("value-{i:04}");
            assert!(arena.set_text_at_path(&[0, 0], &s));
        }
        assert_eq!(
            arena.to_html(),
            "<div dj-id=\"0\" dj-root=\"\"><p dj-id=\"1\">value-1999</p></div>"
        );
        // Compaction kept the string pool bounded instead of leaking all 2000 edits.
        assert!(
            arena.strings.len() < 8192,
            "strings len = {}",
            arena.strings.len()
        );
    }

    #[test]
    fn thousand_row_table_memory_reduction() {
        let mut html = String::from("<div dj-root><h1>Rows</h1><table>");
        for i in 0..1000 {
            html.push_str(&format!(
                "<tr id=\"row-{i}\"><td>item {i}</td><td>{}</td><td>alpha t{i} </td></tr>",
                i % 7
            ));
        }
        html.push_str("</table></div>");
        let vnode = parse_html(&html).expect("parse");
        let shared = StaticVdomTable::from_static_chunks(&[
            "<div dj-root><h1>",
            "</h1><table>",
            "</table></div>",
        ]);
        let arena = VdomArena::from_vnode_shared(&vnode, Some(shared));

        let old_bytes = vnode.retained_bytes();
        let new_bytes = arena.retained_bytes();
        assert_eq!(new_bytes.nodes, old_bytes.nodes);
        assert_eq!(new_bytes.text_nodes, old_bytes.text_nodes);
        let bytes_per_node = new_bytes.total() as f64 / new_bytes.nodes as f64;
        assert!(
            bytes_per_node < 48.0,
            "expected < 48 B/node all-in, got {:.1} B/node ({} B / {} nodes; old was {} B)",
            bytes_per_node,
            new_bytes.total(),
            new_bytes.nodes,
            old_bytes.total()
        );
    }
}
