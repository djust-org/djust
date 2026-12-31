//! Virtual DOM diffing.
//!
//! Computes a minimal `Vec<Patch>` transforming an OLD tree (`VNode` or flat
//! [`VdomArena`]) into a NEW one, and a companion `sync_ids` pass that carries
//! stable `djust_id`s forward from the old tree onto the new tree after a render.
//!
//! Both recursive `VNode` trees and flat `VdomArena` slabs go through the exact
//! same monomorphized `TreeNode` implementation, guaranteeing byte-for-byte
//! patch parity without converting an existing arena back to `VNode` (#4527).
//!
//! Key behaviors (reconstructed from the test suite):
//! - Element nodes are matched positionally (or by `key` when keyed).
//! - `{% if %}` conditional subtrees are wrapped by `<!--dj-if id="X"-->` /
//!   `<!--/dj-if-->` comment markers and matched by boundary id (keyed
//!   subtree diff): id-only-in-old -> `RemoveSubtree`, id-only-in-new ->
//!   `InsertSubtree`, id-in-both -> recurse into the body. Non-boundary
//!   siblings around a boundary are paired by RELATIVE position so a
//!   boundary span-length change never cascades into mis-targeted paths.
//! - Every targeting handle (`d`/`child_d`/`ref_d`) an emitted patch carries
//!   refers to a node present in the OLD tree (#1408 invariant); the only
//!   exceptions are `InsertChild.node` and `InsertSubtree.html` content.

use crate::arena::{ArenaChildren, ArenaNodeRef, StrSpan, VdomArena};
use crate::lis::longest_increasing_subsequence;
use crate::vdom_trace;
use crate::{ChildContext, Namespace, Patch, VNode, ID_KEY_PREFIX};
use ahash::{AHashMap, AHashSet};
use std::borrow::Cow;

// ============================================================================
// Unified read-only node view (`&VNode` and `ArenaNodeRef`)
// ============================================================================

pub(crate) trait TreeChildren<'a>: Copy {
    type Node: TreeNode<'a, Children = Self>;
    fn len(self) -> usize;
    fn get(self, index: usize) -> Option<Self::Node>;
    fn subslice(self, start: usize, end: usize) -> Self;
}

pub(crate) trait TreeNode<'a>: Copy {
    type Children: TreeChildren<'a, Node = Self>;

    fn tag(self) -> &'a str;
    fn is_text(self) -> bool;
    fn is_comment(self) -> bool;
    fn text(self) -> Option<&'a str>;
    fn key(self) -> Option<&'a str>;
    fn has_djust_id(self) -> bool;
    fn djust_id_owned(self) -> Option<String>;
    fn djust_id_cow(self) -> Option<Cow<'a, str>>;
    fn has_attr(self, key: &str) -> bool;
    /// Lookup for non-`dj-id` attributes as a zero-copy `&'a str`.
    fn attr_borrowed(self, key: &str) -> Option<&'a str>;
    /// Sorted non-elided attribute count & indexed pair for `diff_attrs`.
    fn raw_attr_len(self) -> usize;
    fn raw_attr_at(self, idx: usize) -> (&'a str, &'a str);
    fn children(self) -> Self::Children;
    fn to_vnode_owned(self) -> VNode;
    fn to_html_for_client(self, parent: Option<ChildContext>) -> String;
    /// Identity key for `kept_ignores` holder set.
    fn node_identity(self) -> (usize, u32);
    /// If this node lives in an immutable template-shared `StaticSubtree` arena,
    /// return its `(arena_ptr, idx)` so two handles to the same static subtree
    /// can short-circuit diffing in O(1).
    fn static_identity(self) -> Option<(usize, u32)> {
        None
    }
}

impl<'a> TreeChildren<'a> for &'a [VNode] {
    type Node = &'a VNode;

    #[inline]
    fn len(self) -> usize {
        <[VNode]>::len(self)
    }

    #[inline]
    fn get(self, index: usize) -> Option<Self::Node> {
        <[VNode]>::get(self, index)
    }

    #[inline]
    fn subslice(self, start: usize, end: usize) -> Self {
        &self[start..end]
    }
}

impl<'a> TreeNode<'a> for &'a VNode {
    type Children = &'a [VNode];

    #[inline]
    fn tag(self) -> &'a str {
        self.tag.as_str()
    }

    #[inline]
    fn is_text(self) -> bool {
        VNode::is_text(self)
    }

    #[inline]
    fn is_comment(self) -> bool {
        VNode::is_comment(self)
    }

    #[inline]
    fn text(self) -> Option<&'a str> {
        self.text.as_deref()
    }

    #[inline]
    fn key(self) -> Option<&'a str> {
        self.key.as_deref()
    }

    #[inline]
    fn has_djust_id(self) -> bool {
        self.djust_id.is_some()
    }

    #[inline]
    fn djust_id_owned(self) -> Option<String> {
        self.djust_id.as_deref().map(String::from)
    }

    #[inline]
    fn djust_id_cow(self) -> Option<Cow<'a, str>> {
        self.djust_id.as_deref().map(Cow::Borrowed)
    }

    #[inline]
    fn has_attr(self, key: &str) -> bool {
        self.attrs.contains_key(key)
    }

    #[inline]
    fn attr_borrowed(self, key: &str) -> Option<&'a str> {
        self.attrs.get(key).map(String::as_str)
    }

    #[inline]
    fn raw_attr_len(self) -> usize {
        self.attrs.as_slice().len()
    }

    #[inline]
    fn raw_attr_at(self, idx: usize) -> (&'a str, &'a str) {
        let (k, v) = &self.attrs.as_slice()[idx];
        (k.as_str(), v.as_str())
    }

    #[inline]
    fn children(self) -> Self::Children {
        self.children.as_slice()
    }

    #[inline]
    fn to_vnode_owned(self) -> VNode {
        self.clone()
    }

    #[inline]
    fn to_html_for_client(self, parent: Option<ChildContext>) -> String {
        VNode::to_html_for_client(self, parent)
    }

    #[inline]
    fn node_identity(self) -> (usize, u32) {
        (self as *const VNode as usize, 0)
    }
}

impl<'a> TreeChildren<'a> for ArenaChildren<'a> {
    type Node = ArenaNodeRef<'a>;

    #[inline]
    fn len(self) -> usize {
        ArenaChildren::len(self)
    }

    #[inline]
    fn get(self, index: usize) -> Option<Self::Node> {
        ArenaChildren::get(self, index)
    }

    #[inline]
    fn subslice(self, start: usize, end: usize) -> Self {
        ArenaChildren::subslice(self, start, end)
    }
}

impl<'a> TreeNode<'a> for ArenaNodeRef<'a> {
    type Children = ArenaChildren<'a>;

    #[inline]
    fn tag(self) -> &'a str {
        ArenaNodeRef::tag(self)
    }

    #[inline]
    fn is_text(self) -> bool {
        ArenaNodeRef::is_text(self)
    }

    #[inline]
    fn is_comment(self) -> bool {
        ArenaNodeRef::is_comment(self)
    }

    #[inline]
    fn text(self) -> Option<&'a str> {
        ArenaNodeRef::text(self)
    }

    #[inline]
    fn key(self) -> Option<&'a str> {
        ArenaNodeRef::key(self)
    }

    #[inline]
    fn has_djust_id(self) -> bool {
        ArenaNodeRef::has_djust_id(self)
    }

    #[inline]
    fn djust_id_owned(self) -> Option<String> {
        ArenaNodeRef::djust_id(self).map(Cow::into_owned)
    }

    #[inline]
    fn djust_id_cow(self) -> Option<Cow<'a, str>> {
        ArenaNodeRef::djust_id(self)
    }

    #[inline]
    fn has_attr(self, key: &str) -> bool {
        ArenaNodeRef::has_attr(self, key)
    }

    #[inline]
    fn attr_borrowed(self, key: &str) -> Option<&'a str> {
        ArenaNodeRef::attr_borrowed(self, key)
    }

    #[inline]
    fn raw_attr_len(self) -> usize {
        self.raw_attrs().len()
    }

    #[inline]
    fn raw_attr_at(self, idx: usize) -> (&'a str, &'a str) {
        let a = self.raw_attrs()[idx];
        (
            self.arena.sym_str(a.key),
            self.arena.span_str(StrSpan::new(a.val_offset, a.val_len)),
        )
    }

    #[inline]
    fn children(self) -> Self::Children {
        ArenaNodeRef::children(self)
    }

    #[inline]
    fn to_vnode_owned(self) -> VNode {
        ArenaNodeRef::to_vnode(self)
    }

    #[inline]
    fn to_html_for_client(self, parent: Option<ChildContext>) -> String {
        ArenaNodeRef::to_html_for_client(self, parent)
    }

    #[inline]
    fn node_identity(self) -> (usize, u32) {
        (self.arena as *const VdomArena as usize, self.idx)
    }

    #[inline]
    fn static_identity(self) -> Option<(usize, u32)> {
        ArenaNodeRef::static_identity(self)
    }
}

// ============================================================================
// dj-if boundary marker helpers
// ============================================================================

/// If `node` is a dj-if OPEN marker (`<!--dj-if id="X"-->`), return its
/// boundary id `X`. A bare `<!--dj-if-->` legacy placeholder (no id) is NOT a
/// keyed boundary and returns `None`.
fn dj_if_open_id<'a, T: TreeNode<'a>>(node: T) -> Option<String> {
    if !node.is_comment() {
        return None;
    }
    let text = node.text()?;
    let trimmed = text.trim();
    let after = trimmed.strip_prefix("dj-if")?;
    if !after.starts_with(' ') && !after.starts_with('\t') {
        return None;
    }
    let key = "id=\"";
    let start = after.find(key)? + key.len();
    let rest = &after[start..];
    let end = rest.find('"')?;
    Some(rest[..end].to_string())
}

/// True if `node` is a dj-if CLOSE marker (`<!--/dj-if-->`).
fn is_dj_if_close<'a, T: TreeNode<'a>>(node: T) -> bool {
    node.is_comment() && node.text().map(|t| t.trim()) == Some("/dj-if")
}

/// A top-level dj-if boundary within a children slice: the open-marker local
/// index, the matching close-marker local index, and the boundary id.
#[derive(Debug, Clone)]
struct Boundary {
    id: String,
    open: usize,
    close: usize,
}

/// Scan `children` for TOP-LEVEL dj-if boundary pairs (depth-counted so nested
/// boundaries are skipped — only the outermost pair at this level is returned).
/// Also returns a mask marking every index that falls inside any boundary range
/// (open through close, inclusive), so callers can pair the remaining
/// non-boundary siblings by relative position.
fn find_top_level_boundaries<'a, C: TreeChildren<'a>>(children: C) -> (Vec<Boundary>, Vec<bool>) {
    let len = children.len();
    let mut boundaries = Vec::new();
    let mut excluded = vec![false; len];
    let mut i = 0;
    while i < len {
        let Some(node_i) = children.get(i) else {
            break;
        };
        if let Some(id) = dj_if_open_id(node_i) {
            let mut depth = 1usize;
            let mut j = i + 1;
            let mut close = None;
            while j < len {
                let Some(node_j) = children.get(j) else {
                    break;
                };
                if dj_if_open_id(node_j).is_some() {
                    depth += 1;
                } else if is_dj_if_close(node_j) {
                    depth -= 1;
                    if depth == 0 {
                        close = Some(j);
                        break;
                    }
                }
                j += 1;
            }
            if let Some(close) = close {
                for e in excluded.iter_mut().take(close + 1).skip(i) {
                    *e = true;
                }
                boundaries.push(Boundary { id, open: i, close });
                i = close + 1;
                continue;
            }
        }
        i += 1;
    }
    (boundaries, excluded)
}

fn non_boundary_count_before(excluded: &[bool], open: usize) -> usize {
    (0..open).filter(|&k| !excluded[k]).count()
}

fn serialize_boundary_html<'a, C: TreeChildren<'a>>(
    children: C,
    open: usize,
    close: usize,
    kids: Option<ChildContext>,
) -> String {
    let mut html = String::new();
    for i in open..=close {
        if let Some(child) = children.get(i) {
            html.push_str(&child.to_html_for_client(kids));
        }
    }
    html
}

// ============================================================================
// Node kind compatibility
// ============================================================================

fn positionally_compatible<'a, O: TreeNode<'a>, N: TreeNode<'a>>(a: O, b: N) -> bool {
    a.is_comment() == b.is_comment()
}

// ============================================================================
// dj-update="ignore" elements
// ============================================================================

fn is_ignored<'a, T: TreeNode<'a>>(node: T) -> bool {
    node.attr_borrowed("dj-update") == Some("ignore")
}

fn html_id<'a, T: TreeNode<'a>>(node: T) -> Option<&'a str> {
    node.attr_borrowed("id").filter(|id| !id.is_empty())
}

fn is_other_ignored_element<'a, 'b, O: TreeNode<'a>, N: TreeNode<'b>>(old: O, new: N) -> bool {
    (is_ignored(old) || is_ignored(new)) && (old.key() != new.key() || html_id(old) != html_id(new))
}

fn keeps_ignored_content<'a, O: TreeNode<'a>, N: TreeNode<'a>>(old: O, new: N) -> bool {
    old.tag() == new.tag()
        && is_ignored(old)
        && is_ignored(new)
        && !is_other_ignored_element(old, new)
}

fn has_id_derived_key<'a, T: TreeNode<'a>>(node: T) -> bool {
    let explicit = |name: &str| node.attr_borrowed(name).is_some_and(|v| !v.is_empty());
    node.key().is_some_and(|k| k.starts_with(ID_KEY_PREFIX))
        && !explicit("dj-key")
        && !explicit("data-key")
}

/// An ignored element that keeps its content, as child-index paths from the
/// two roots.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct KeptIgnore {
    pub old_path: Vec<usize>,
    pub new_path: Vec<usize>,
}

/// The `dj-update="ignore"` elements of `new` that keep their old content,
/// outermost only, each with its counterpart in `old`.
pub fn kept_ignores(old: &VNode, new: &VNode) -> Vec<KeptIgnore> {
    kept_ignores_generic(old, new)
}

/// [`kept_ignores`] reading the old tree directly from a [`VdomArena`].
pub fn kept_ignores_from_arena(old: &VdomArena, new: &VNode) -> Vec<KeptIgnore> {
    if old.is_empty() {
        return Vec::new();
    }
    kept_ignores_generic(old.root(), new)
}

/// [`kept_ignores`] reading the old subtree directly from an [`ArenaNodeRef`].
pub fn kept_ignores_from_arena_node(old: ArenaNodeRef<'_>, new: &VNode) -> Vec<KeptIgnore> {
    kept_ignores_generic(old, new)
}

fn kept_ignores_generic<'a, O: TreeNode<'a>, N: TreeNode<'a>>(old: O, new: N) -> Vec<KeptIgnore> {
    fn mark<'a, N: TreeNode<'a>>(node: N, holders: &mut AHashSet<(usize, u32)>) -> bool {
        let mut found = is_ignored(node);
        if !found {
            let children = node.children();
            for i in 0..children.len() {
                if let Some(child) = children.get(i) {
                    found |= mark(child, holders);
                }
            }
        }
        if found {
            holders.insert(node.node_identity());
        }
        found
    }
    fn walk<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
        old: O,
        new: N,
        holders: &AHashSet<(usize, u32)>,
        at: &mut KeptIgnore,
        out: &mut Vec<KeptIgnore>,
    ) {
        if old.tag() != new.tag() || is_other_ignored_element(old, new) {
            return;
        }
        if is_ignored(new) {
            if keeps_ignored_content(old, new) {
                out.push(at.clone());
            }
            return;
        }
        let oc = old.children();
        let nc = new.children();
        for (oi, ni) in pair_children(oc, nc) {
            let (Some(old_child), Some(new_child)) = (oc.get(oi), nc.get(ni)) else {
                continue;
            };
            if holders.contains(&new_child.node_identity()) {
                at.old_path.push(oi);
                at.new_path.push(ni);
                walk(old_child, new_child, holders, at, out);
                at.old_path.pop();
                at.new_path.pop();
            }
        }
    }
    let mut holders = AHashSet::new();
    let mut out = Vec::new();
    if mark(new, &mut holders) {
        let mut at = KeptIgnore {
            old_path: Vec::new(),
            new_path: Vec::new(),
        };
        walk(old, new, &holders, &mut at, &mut out);
    }
    out
}

// ============================================================================
// Sibling pairing
// ============================================================================

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
enum SiblingKey<'a> {
    Key(&'a str),
    IgnoredId(&'a str),
    IgnoredTag(&'a str),
}

struct SiblingKeys<'a> {
    old: Vec<Option<SiblingKey<'a>>>,
    new: Vec<Option<SiblingKey<'a>>>,
    old_at: AHashMap<SiblingKey<'a>, usize>,
    new_at: AHashMap<SiblingKey<'a>, usize>,
    by_ignore: bool,
}

type Pairs = Vec<(usize, usize)>;

impl<'a> SiblingKeys<'a> {
    fn of<O: TreeNode<'a>, N: TreeNode<'a>>(
        old: &[(usize, O)],
        new: &[(usize, N)],
    ) -> Option<Self> {
        let keyed = new.iter().any(|(_, n)| n.key().is_some());
        let mut ignored = false;
        let mut ids: AHashSet<&'a str> = AHashSet::new();
        for (_, n) in old {
            if is_ignored(*n) {
                ignored = true;
                ids.extend(html_id(*n));
            }
        }
        for (_, n) in new {
            if is_ignored(*n) {
                ignored = true;
                ids.extend(html_id(*n));
            }
        }
        if !keyed && !ignored {
            return None;
        }
        let key_of = |n_key: Option<&'a str>,
                      n_id: Option<&'a str>,
                      n_ignored: bool,
                      n_tag: &'a str|
         -> Option<SiblingKey<'a>> {
            if let Some(key) = n_key {
                return keyed.then_some(SiblingKey::Key(key));
            }
            if !ignored {
                return None;
            }
            match n_id {
                Some(id) => ids.contains(id).then_some(SiblingKey::IgnoredId(id)),
                None => n_ignored.then_some(SiblingKey::IgnoredTag(n_tag)),
            }
        };
        let mut old_keys: Vec<Option<SiblingKey<'a>>> = old
            .iter()
            .map(|(_, n)| key_of(n.key(), html_id(*n), is_ignored(*n), n.tag()))
            .collect();
        let mut new_keys: Vec<Option<SiblingKey<'a>>> = new
            .iter()
            .map(|(_, n)| key_of(n.key(), html_id(*n), is_ignored(*n), n.tag()))
            .collect();

        let mut repeated: AHashSet<SiblingKey<'a>> = AHashSet::new();
        let mut positions = |keys: &[Option<SiblingKey<'a>>]| {
            let mut at = AHashMap::with_capacity(keys.len());
            for (pos, key) in keys.iter().enumerate() {
                if let Some(key) = key {
                    if at.insert(*key, pos).is_some() {
                        repeated.insert(*key);
                    }
                }
            }
            at
        };
        let mut old_at = positions(&old_keys);
        let mut new_at = positions(&new_keys);

        if ignored || !repeated.is_empty() {
            let unusable = |key: &SiblingKey<'a>| {
                repeated.contains(key)
                    || !(matches!(key, SiblingKey::Key(_))
                        || (old_at.contains_key(key) && new_at.contains_key(key)))
            };
            for keys in [&mut old_keys, &mut new_keys] {
                for slot in keys.iter_mut() {
                    if slot.as_ref().is_some_and(&unusable) {
                        *slot = None;
                    }
                }
            }
            old_at.retain(|key, pos| old_keys[*pos].as_ref() == Some(key));
            new_at.retain(|key, pos| new_keys[*pos].as_ref() == Some(key));
        }
        let by_ignore = ignored && new_at.keys().any(|key| !matches!(key, SiblingKey::Key(_)));
        (keyed || by_ignore).then_some(SiblingKeys {
            old: old_keys,
            new: new_keys,
            old_at,
            new_at,
            by_ignore,
        })
    }

    fn matched(&self) -> Pairs {
        self.new
            .iter()
            .enumerate()
            .filter_map(|(np, key)| Some((*self.old_at.get(&(*key)?)?, np)))
            .collect()
    }

    fn positional(&self) -> Pairs {
        fn unkeyed<'k>(keys: &'k [Option<SiblingKey<'_>>]) -> impl Iterator<Item = usize> + 'k {
            (0..keys.len()).filter(|&pos| keys[pos].is_none())
        }
        unkeyed(&self.old).zip(unkeyed(&self.new)).collect()
    }
}

fn siblings_left_in_place(mut units: Vec<(usize, usize)>) -> AHashSet<usize> {
    units.sort_unstable();
    let old_order: Vec<usize> = units.iter().map(|&(_, old)| old).collect();
    longest_increasing_subsequence(&old_order)
        .into_iter()
        .map(|i| units[i].0)
        .collect()
}

fn child_ns<'a, T: TreeNode<'a>>(kids: Option<ChildContext>, child: T) -> Option<Namespace> {
    kids.map(|kids| kids.child_namespace_tag(child.tag()))
}

// ============================================================================
// Public: diff_nodes / diff_arena_vs_vnode / diff_arenas
// ============================================================================

fn emits_virtual_ops<'a, T: TreeNode<'a>>(parent: T) -> bool {
    parent.has_attr("dj-virtual")
}

/// The patches transforming `old` into `new`.
pub fn diff_nodes(old: &VNode, new: &VNode, path: &[usize]) -> Vec<Patch> {
    diff_nodes_in(old, new, path, None)
}

/// [`diff_nodes`] where `ns` is the namespace of the element `new`.
pub fn diff_nodes_in(
    old: &VNode,
    new: &VNode,
    path: &[usize],
    ns: Option<Namespace>,
) -> Vec<Patch> {
    let mut patches = Vec::new();
    diff_node_into(old, new, path, None, &mut patches, ns);
    patches
}

/// Diff an existing [`VdomArena`] against a newly parsed [`VNode`] directly.
pub fn diff_arena_vs_vnode_in(
    old: &VdomArena,
    new: &VNode,
    path: &[usize],
    ns: Option<Namespace>,
) -> Vec<Patch> {
    if old.is_empty() {
        return Vec::new();
    }
    let mut patches = Vec::new();
    diff_node_into(old.root(), new, path, None, &mut patches, ns);
    patches
}

/// Diff a single [`ArenaNodeRef`] subtree against a [`VNode`] directly.
pub fn diff_arena_node_vs_vnode_in(
    old: ArenaNodeRef<'_>,
    new: &VNode,
    path: &[usize],
    ns: Option<Namespace>,
) -> Vec<Patch> {
    let mut patches = Vec::new();
    diff_node_into(old, new, path, None, &mut patches, ns);
    patches
}

/// Diff two [`VdomArena`] trees directly (with O(1) skip for shared static subtrees).
pub fn diff_arenas_in(
    old: &VdomArena,
    new: &VdomArena,
    path: &[usize],
    ns: Option<Namespace>,
) -> Vec<Patch> {
    if old.is_empty() || new.is_empty() {
        return Vec::new();
    }
    let mut patches = Vec::new();
    diff_node_into(old.root(), new.root(), path, None, &mut patches, ns);
    patches
}

fn diff_node_into<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
    old: O,
    new: N,
    path: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    ns: Option<Namespace>,
) {
    // O(1) fast path: identical immutable template-shared static subtree nodes
    // have identical tags, non-`dj-id` attrs, text, and descendants.
    if let (Some(oi), Some(ni)) = (old.static_identity(), new.static_identity()) {
        if oi == ni {
            return;
        }
    }

    if old.tag() != new.tag() || is_other_ignored_element(old, new) {
        vdom_trace!("Replace at {:?}: <{}> -> <{}>", path, old.tag(), new.tag());
        out.push(Patch::Replace {
            path: path.to_vec(),
            d: old.djust_id_owned(),
            node: new.to_vnode_owned(),
        });
        return;
    }

    if new.is_text() || new.is_comment() {
        if old.text() != new.text() {
            let (parent_d, index) = match (pid, path.last()) {
                (Some(pid), Some(&index)) => (Some(pid.to_string()), Some(index)),
                _ => (None, None),
            };
            out.push(Patch::SetText {
                path: path.to_vec(),
                d: old.djust_id_owned(),
                text: new.text().unwrap_or_default().to_string(),
                parent_d,
                index,
            });
        }
        return;
    }

    diff_attrs(old, new, path, out);

    if keeps_ignored_content(old, new) {
        return;
    }

    if old.has_attr("data-djust-replace") && new.has_attr("data-djust-replace") {
        diff_children_replace_mode(old, new, path, out);
        return;
    }

    let old_id = old.djust_id_cow();
    diff_children(
        old.children(),
        new.children(),
        0,
        0,
        path,
        old_id.as_deref(),
        out,
        emits_virtual_ops(new),
        ns.map(|ns| ns.children_of_tag(new.tag(), new.attr_borrowed("encoding"))),
    );
}

// ============================================================================
// Attribute diff
// ============================================================================

fn diff_attrs<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
    old: O,
    new: N,
    path: &[usize],
    out: &mut Vec<Patch>,
) {
    use std::cmp::Ordering;
    let d = || old.djust_id_owned();
    let old_len = old.raw_attr_len();
    let new_len = new.raw_attr_len();
    let mut removed: Vec<&'a str> = Vec::new();
    let (mut i, mut j) = (0, 0);
    while i < old_len || j < new_len {
        let order = match (i < old_len, j < new_len) {
            (true, true) => old.raw_attr_at(i).0.cmp(new.raw_attr_at(j).0),
            (true, false) => Ordering::Less,
            _ => Ordering::Greater,
        };
        match order {
            Ordering::Less => {
                let key = old.raw_attr_at(i).0;
                if !key.starts_with("dj-") {
                    removed.push(key);
                }
                i += 1;
            }
            Ordering::Greater | Ordering::Equal => {
                let (key, new_val) = new.raw_attr_at(j);
                let unchanged = order == Ordering::Equal && old.raw_attr_at(i).1 == new_val;
                if key != "dj-id" && !unchanged {
                    out.push(Patch::SetAttr {
                        path: path.to_vec(),
                        d: d(),
                        key: key.to_string(),
                        value: new_val.to_string(),
                    });
                }
                if order == Ordering::Equal {
                    i += 1;
                }
                j += 1;
            }
        }
    }
    for key in removed {
        out.push(Patch::RemoveAttr {
            path: path.to_vec(),
            d: d(),
            key: key.to_string(),
        });
    }
}

// ============================================================================
// data-djust-replace mode
// ============================================================================

fn diff_children_replace_mode<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
    old: O,
    new: N,
    path: &[usize],
    out: &mut Vec<Patch>,
) {
    let d = old.djust_id_owned();
    let old_children = old.children();
    for i in (0..old_children.len()).rev() {
        let child_d = old_children.get(i).and_then(|c| c.djust_id_owned());
        out.push(Patch::RemoveChild {
            path: path.to_vec(),
            d: d.clone(),
            index: i,
            child_d,
        });
    }
    let new_children = new.children();
    for i in 0..new_children.len() {
        if let Some(child) = new_children.get(i) {
            out.push(Patch::InsertChild {
                path: path.to_vec(),
                d: d.clone(),
                index: i,
                node: child.to_vnode_owned(),
                ref_d: None,
            });
        }
    }
}

// ============================================================================
// Child reconciliation (dj-if boundaries + keyed/unkeyed)
// ============================================================================

#[allow(clippy::too_many_arguments)]
fn diff_children<'a, OC: TreeChildren<'a>, NC: TreeChildren<'a>>(
    old: OC,
    new: NC,
    old_off: usize,
    new_off: usize,
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    virtual_parent: bool,
    kids: Option<ChildContext>,
) {
    let (old_boundaries, old_excluded) = find_top_level_boundaries(old);
    let (new_boundaries, new_excluded) = find_top_level_boundaries(new);
    let mut old_nb: Vec<(usize, OC::Node)> = Vec::with_capacity(old.len());
    for (i, &excl) in old_excluded.iter().enumerate() {
        if !excl {
            if let Some(n) = old.get(i) {
                old_nb.push((old_off + i, n));
            }
        }
    }
    let mut new_nb: Vec<(usize, NC::Node)> = Vec::with_capacity(new.len());
    for (i, &excl) in new_excluded.iter().enumerate() {
        if !excl {
            if let Some(n) = new.get(i) {
                new_nb.push((new_off + i, n));
            }
        }
    }

    let keys = (!virtual_parent)
        .then(|| SiblingKeys::of(&old_nb, &new_nb))
        .flatten();
    let in_place: Option<AHashSet<usize>> = keys.as_ref().and_then(|keys| {
        let mut units: Vec<(usize, usize)> = Vec::new();
        if !old_boundaries.is_empty() && !new_boundaries.is_empty() {
            let old_open: AHashMap<&str, usize> = old_boundaries
                .iter()
                .map(|b| (b.id.as_str(), old_off + b.open))
                .collect();
            units.extend(
                new_boundaries
                    .iter()
                    .filter_map(|b| Some((new_off + b.open, *old_open.get(b.id.as_str())?))),
            );
        }
        if units.is_empty() && !keys.by_ignore {
            return None;
        }
        let positional = keys.positional();
        units.extend(
            keys.matched()
                .into_iter()
                .chain(
                    positional
                        .into_iter()
                        .filter(|&(op, np)| positionally_compatible(old_nb[op].1, new_nb[np].1)),
                )
                .map(|(op, np)| (new_nb[np].0, old_nb[op].0)),
        );
        Some(siblings_left_in_place(units))
    });

    if !old_boundaries.is_empty() || !new_boundaries.is_empty() {
        let new_ids: AHashMap<&str, &Boundary> =
            new_boundaries.iter().map(|b| (b.id.as_str(), b)).collect();
        let old_ids: AHashMap<&str, &Boundary> =
            old_boundaries.iter().map(|b| (b.id.as_str(), b)).collect();
        let new_ordinals: AHashMap<&str, usize> = new_boundaries
            .iter()
            .enumerate()
            .map(|(i, b)| (b.id.as_str(), i))
            .collect();

        for (old_ordinal, ob) in old_boundaries.iter().enumerate() {
            if let Some(nb) = new_ids.get(ob.id.as_str()) {
                let old_key = (
                    non_boundary_count_before(&old_excluded, ob.open),
                    old_ordinal,
                );
                let new_key = (
                    non_boundary_count_before(&new_excluded, nb.open),
                    new_ordinals[ob.id.as_str()],
                );
                let moved = match &in_place {
                    Some(in_place) => !in_place.contains(&(new_off + nb.open)),
                    None => old_key != new_key,
                };
                if moved {
                    out.push(Patch::MoveSubtree {
                        id: ob.id.clone(),
                        path: ppath.to_vec(),
                        d: pid.map(|s| s.to_string()),
                        index: new_off + nb.open,
                    });
                }
                let old_body = old.subslice(ob.open + 1, ob.close);
                let new_body = new.subslice(nb.open + 1, nb.close);
                diff_children(
                    old_body,
                    new_body,
                    old_off + ob.open + 1,
                    new_off + nb.open + 1,
                    ppath,
                    pid,
                    out,
                    virtual_parent,
                    kids,
                );
            } else {
                out.push(Patch::RemoveSubtree { id: ob.id.clone() });
            }
        }
        for nb in &new_boundaries {
            if !old_ids.contains_key(nb.id.as_str()) {
                out.push(Patch::InsertSubtree {
                    id: nb.id.clone(),
                    path: ppath.to_vec(),
                    d: pid.map(|s| s.to_string()),
                    index: new_off + nb.open,
                    html: serialize_boundary_html(new, nb.open, nb.close, kids),
                });
            }
        }
    }

    if virtual_parent {
        reconcile_virtual(&old_nb, &new_nb, ppath, pid, out, kids);
    } else if let Some(keys) = &keys {
        reconcile_keyed(
            &old_nb,
            &new_nb,
            keys,
            in_place.as_ref(),
            ppath,
            pid,
            out,
            kids,
        );
    } else {
        reconcile_indexed(&old_nb, &new_nb, ppath, pid, out, kids);
    }
}

fn reconcile_virtual<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
    old_nb: &[(usize, O)],
    new_nb: &[(usize, N)],
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    kids: Option<ChildContext>,
) {
    let Some(reason) = virtual_keyed_unsupported(old_nb, new_nb) else {
        reconcile_virtual_keyed(old_nb, new_nb, ppath, pid, out, kids);
        return;
    };
    vdom_trace!(
        "DJE-052: [dj-virtual] children fell back to index diffing: {}",
        reason
    );
    tracing::warn!(
        "DJE-052: a [dj-virtual] container's children {} — falling back to \
         index-addressed diffing, which cannot address items outside the \
         client's visible window. Give every child a unique dj-key.",
        reason
    );
    match SiblingKeys::of(old_nb, new_nb) {
        Some(keys) => reconcile_keyed(old_nb, new_nb, &keys, None, ppath, pid, out, kids),
        None => reconcile_indexed(old_nb, new_nb, ppath, pid, out, kids),
    }
}

fn virtual_keyed_unsupported<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
    old_nb: &[(usize, O)],
    new_nb: &[(usize, N)],
) -> Option<&'static str> {
    if new_nb.iter().any(|(_, n)| n.key().is_none())
        || old_nb.iter().any(|(_, n)| n.key().is_none())
    {
        return Some("include a child with no dj-key");
    }
    let mut seen_old: AHashSet<&str> = AHashSet::new();
    for (_, n) in old_nb {
        if let Some(k) = n.key() {
            if !seen_old.insert(k) {
                return Some("include a duplicate dj-key");
            }
        }
    }
    let mut seen_new: AHashSet<&str> = AHashSet::new();
    for (_, n) in new_nb {
        if let Some(k) = n.key() {
            if !seen_new.insert(k) {
                return Some("include a duplicate dj-key");
            }
        }
    }
    None
}

fn reconcile_virtual_keyed<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
    old_nb: &[(usize, O)],
    new_nb: &[(usize, N)],
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    kids: Option<ChildContext>,
) {
    let mut old_pos: AHashMap<&str, usize> = AHashMap::new();
    for (i, (_, n)) in old_nb.iter().enumerate() {
        if let Some(k) = n.key() {
            old_pos.entry(k).or_insert(i);
        }
    }

    let new_keyed: Vec<(usize, usize, &str, N)> = new_nb
        .iter()
        .filter_map(|&(abs, n)| n.key().map(|k| (abs, k, n)))
        .enumerate()
        .map(|(i, (abs, k, n))| (i, abs, k, n))
        .collect();

    let new_key_set: AHashSet<&str> = new_keyed.iter().map(|(_, _, k, _)| *k).collect();
    for (_, n) in old_nb {
        if let Some(k) = n.key() {
            if !new_key_set.contains(k) {
                out.push(Patch::VirtualRemove {
                    path: ppath.to_vec(),
                    d: pid.map(|s| s.to_string()),
                    key: k.to_string(),
                });
            }
        }
    }

    let survivors: Vec<(&str, usize)> = new_keyed
        .iter()
        .filter_map(|(_, _, k, _)| old_pos.get(k).map(|oi| (*k, *oi)))
        .collect();
    let old_seq: Vec<usize> = survivors.iter().map(|(_, oi)| *oi).collect();
    let stable_positions = longest_increasing_subsequence(&old_seq);
    let stable: AHashSet<&str> = stable_positions
        .iter()
        .filter_map(|si| survivors.get(*si).map(|(k, _)| *k))
        .collect();

    for &(_, _abs, key, new_node) in &new_keyed {
        let Some(&oi) = old_pos.get(key) else {
            continue;
        };
        let (_, old_node) = old_nb[oi];
        let mut inner: Vec<Patch> = Vec::new();
        diff_node_into(
            old_node,
            new_node,
            &[],
            None,
            &mut inner,
            child_ns(kids, new_node),
        );
        if !inner.is_empty() {
            out.push(Patch::VirtualUpdate {
                path: ppath.to_vec(),
                d: pid.map(|s| s.to_string()),
                key: key.to_string(),
                patches: inner,
            });
        }
    }

    for &(i, _, key, node) in new_keyed.iter().rev() {
        let before_key = new_keyed.get(i + 1).map(|(_, _, k, _)| (*k).to_string());

        if old_pos.contains_key(key) {
            if !stable.contains(key) {
                out.push(Patch::VirtualMove {
                    path: ppath.to_vec(),
                    d: pid.map(|s| s.to_string()),
                    key: key.to_string(),
                    before_key,
                });
            }
        } else {
            out.push(Patch::VirtualInsert {
                path: ppath.to_vec(),
                d: pid.map(|s| s.to_string()),
                key: key.to_string(),
                node: node.to_vnode_owned(),
                before_key,
            });
        }
    }
}

fn reconcile_indexed<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
    old_nb: &[(usize, O)],
    new_nb: &[(usize, N)],
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    kids: Option<ChildContext>,
) {
    let common = old_nb.len().min(new_nb.len());
    for i in 0..common {
        let (old_abs, old_node) = old_nb[i];
        let (new_abs, new_node) = new_nb[i];
        if positionally_compatible(old_node, new_node) {
            let mut child_path = ppath.to_vec();
            child_path.push(new_abs);
            diff_node_into(
                old_node,
                new_node,
                &child_path,
                pid,
                out,
                child_ns(kids, new_node),
            );
        } else {
            push_remove_child(old_abs, old_node, ppath, pid, out);
            push_insert_child(new_abs, new_node, ppath, pid, out);
        }
    }
    for i in (common..old_nb.len()).rev() {
        let (old_abs, old_node) = old_nb[i];
        push_remove_child(old_abs, old_node, ppath, pid, out);
    }
    for &(new_abs, new_node) in new_nb.iter().skip(common) {
        push_insert_child(new_abs, new_node, ppath, pid, out);
    }
}

#[allow(clippy::too_many_arguments)]
fn reconcile_keyed<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
    old_nb: &[(usize, O)],
    new_nb: &[(usize, N)],
    keys: &SiblingKeys<'a>,
    in_place: Option<&AHashSet<usize>>,
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    kids: Option<ChildContext>,
) {
    warn_duplicate_keys(old_nb, new_nb);

    let is_separator = |n: N| {
        n.is_text()
            && n.text()
                .is_some_and(djust_base::html_whitespace::is_html_whitespace_only)
    };
    if new_nb
        .iter()
        .any(|(_, n)| n.key().is_none() && !is_separator(*n))
        && new_nb
            .iter()
            .any(|(_, n)| n.key().is_some() && !has_id_derived_key(*n))
    {
        vdom_trace!("DJE-050: Mixed keyed/unkeyed siblings during keyed diff");
        tracing::warn!(
            "DJE-050: Mixed keyed/unkeyed siblings detected during keyed diff; \
             reconciliation may be suboptimal"
        );
    }

    let has_unkeyed = keys.old.iter().chain(&keys.new).any(Option::is_none);
    let matched = keys.matched();

    // 1) Remove old effective-keyed children absent from new.
    for (pos, &(old_abs, old_node)) in old_nb.iter().enumerate() {
        if keys.old[pos].is_some_and(|k| !keys.new_at.contains_key(&k)) {
            push_remove_child(old_abs, old_node, ppath, pid, out);
        }
    }

    // 2) Positional group = effectively-unkeyed siblings.
    let old_pos: Vec<(usize, O)> = old_nb
        .iter()
        .zip(&keys.old)
        .filter(|(_, key)| key.is_none())
        .map(|(sibling, _)| *sibling)
        .collect();
    let new_pos: Vec<(usize, N)> = new_nb
        .iter()
        .zip(&keys.new)
        .filter(|(_, key)| key.is_none())
        .map(|(sibling, _)| *sibling)
        .collect();
    let common = old_pos.len().min(new_pos.len());
    for i in 0..common {
        let (old_abs, old_node) = old_pos[i];
        let (new_abs, new_node) = new_pos[i];
        let displaced = match in_place {
            Some(in_place) => !in_place.contains(&new_abs),
            None => old_abs != new_abs,
        };
        if displaced && !old_node.has_djust_id() {
            push_remove_child(old_abs, old_node, ppath, pid, out);
            push_insert_child(new_abs, new_node, ppath, pid, out);
        } else if positionally_compatible(old_node, new_node) {
            if displaced {
                out.push(Patch::MoveChild {
                    path: ppath.to_vec(),
                    d: pid.map(|s| s.to_string()),
                    from: old_abs,
                    to: new_abs,
                    child_d: old_node.djust_id_owned(),
                });
            }
            let mut child_path = ppath.to_vec();
            child_path.push(new_abs);
            diff_node_into(
                old_node,
                new_node,
                &child_path,
                pid,
                out,
                child_ns(kids, new_node),
            );
        } else {
            push_remove_child(old_abs, old_node, ppath, pid, out);
            push_insert_child(new_abs, new_node, ppath, pid, out);
        }
    }
    for i in (common..old_pos.len()).rev() {
        let (old_abs, old_node) = old_pos[i];
        push_remove_child(old_abs, old_node, ppath, pid, out);
    }
    for &(new_abs, new_node) in new_pos.iter().skip(common) {
        push_insert_child(new_abs, new_node, ppath, pid, out);
    }

    // 3) Recurse into matched effective-keyed pairs.
    for &(op, np) in &matched {
        let (_, old_node) = old_nb[op];
        let (new_abs, new_node) = new_nb[np];
        let mut child_path = ppath.to_vec();
        child_path.push(new_abs);
        diff_node_into(
            old_node,
            new_node,
            &child_path,
            pid,
            out,
            child_ns(kids, new_node),
        );
    }

    // 4) Insert new effective-keyed children absent from old.
    for (pos, &(new_abs, new_node)) in new_nb.iter().enumerate() {
        if keys.new[pos].is_some_and(|k| !keys.old_at.contains_key(&k)) {
            push_insert_child(new_abs, new_node, ppath, pid, out);
        }
    }

    // 5) Moves for matched effective-keyed pairs.
    let keep: AHashSet<usize> = if let Some(in_place) = in_place {
        matched
            .iter()
            .map(|&(_, np)| np)
            .filter(|&np| in_place.contains(&new_nb[np].0))
            .collect()
    } else if has_unkeyed {
        let mut s = AHashSet::new();
        for &(op, np) in &matched {
            if old_nb[op].0 == new_nb[np].0 {
                s.insert(np);
            }
        }
        s
    } else {
        let old_seq: Vec<usize> = matched.iter().map(|&(op, _)| op).collect();
        let lis = longest_increasing_subsequence(&old_seq);
        lis.iter().map(|&seq_i| matched[seq_i].1).collect()
    };

    for &(op, np) in &matched {
        if keep.contains(&np) {
            continue;
        }
        let (old_abs, old_node) = old_nb[op];
        let (new_abs, _) = new_nb[np];
        out.push(Patch::MoveChild {
            path: ppath.to_vec(),
            d: pid.map(|s| s.to_string()),
            from: old_abs,
            to: new_abs,
            child_d: old_node.djust_id_owned(),
        });
    }
}

fn warn_duplicate_keys<'a, O: TreeNode<'a>, N: TreeNode<'a>>(
    old_nb: &[(usize, O)],
    new_nb: &[(usize, N)],
) {
    let mut ambiguous: AHashSet<&str> = AHashSet::new();
    let mut seen_old: AHashSet<&str> = AHashSet::new();
    for (_, n) in old_nb {
        if let Some(k) = n.key() {
            if !seen_old.insert(k) && ambiguous.insert(k) {
                vdom_trace!("DJE-051: Duplicate dj-key in old children: {}", k);
                tracing::warn!(
                    "DJE-051: Duplicate dj-key '{}' in old children (each keyed sibling \
                     must have a unique key; ambiguous keys fall back to positional diffing)",
                    k
                );
            }
        }
    }
    let mut seen_new: AHashSet<&str> = AHashSet::new();
    for (_, n) in new_nb {
        if let Some(k) = n.key() {
            if !seen_new.insert(k) && ambiguous.insert(k) {
                vdom_trace!("DJE-051: Duplicate dj-key in new children: {}", k);
                tracing::warn!(
                    "DJE-051: Duplicate dj-key '{}' in new children (each keyed sibling \
                     must have a unique key; ambiguous keys fall back to positional diffing)",
                    k
                );
            }
        }
    }
}

fn push_remove_child<'a, O: TreeNode<'a>>(
    old_abs: usize,
    old_node: O,
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
) {
    out.push(Patch::RemoveChild {
        path: ppath.to_vec(),
        d: pid.map(|s| s.to_string()),
        index: old_abs,
        child_d: old_node.djust_id_owned(),
    });
}

fn push_insert_child<'a, N: TreeNode<'a>>(
    new_abs: usize,
    new_node: N,
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
) {
    out.push(Patch::InsertChild {
        path: ppath.to_vec(),
        d: pid.map(|s| s.to_string()),
        index: new_abs,
        node: new_node.to_vnode_owned(),
        ref_d: None,
    });
}

// ============================================================================
// Public: sync_ids
// ============================================================================

/// Copy stable `djust_id`s (and the matching `dj-id` attribute) from `old` onto
/// the logically-corresponding nodes of `new`, in place.
pub fn sync_ids(old: &VNode, new: &mut VNode) {
    sync_ids_generic(old, new);
}

/// [`sync_ids`] reading the old tree directly from a [`VdomArena`].
pub fn sync_ids_from_arena(old: &VdomArena, new: &mut VNode) {
    if !old.is_empty() {
        sync_ids_generic(old.root(), new);
    }
}

/// [`sync_ids`] reading the old subtree directly from an [`ArenaNodeRef`].
pub fn sync_ids_from_arena_node(old: ArenaNodeRef<'_>, new: &mut VNode) {
    sync_ids_generic(old, new);
}

fn sync_ids_generic<'a, O: TreeNode<'a>>(old: O, new: &mut VNode) {
    if old.tag() != new.tag.as_str() || is_other_ignored_element(old, &*new) {
        return;
    }
    if let Some(old_id) = old.djust_id_cow() {
        let id_str = old_id.as_ref();
        new.djust_id = Some(Box::<str>::from(id_str));
        if new.attrs.contains_key("dj-id") || old.has_attr("dj-id") {
            new.attrs.insert("dj-id".to_string(), id_str.to_string());
        }
    }
    let pairs = {
        let new_children: &[VNode] = new.children.as_slice();
        pair_children_diff_lt(old.children(), new_children)
    };
    let oc = old.children();
    for (oi, ni) in pairs {
        if let Some(old_child) = oc.get(oi) {
            sync_ids_generic(old_child, &mut new.children[ni]);
        }
    }
}

/// [`pair_children`] allowing distinct lifetimes on `old` and `new` (needed by
/// `sync_ids_generic` so the borrow of `new.children` ends before mutating it).
fn pair_children_diff_lt<'a, 'b, OC: TreeChildren<'a>, NC: TreeChildren<'b>>(
    old: OC,
    new: NC,
) -> Pairs {
    fn pair<'a, 'b, OC: TreeChildren<'a>, NC: TreeChildren<'b>>(
        old: OC,
        new: NC,
        old_off: usize,
        new_off: usize,
        out: &mut Pairs,
    ) {
        let (old_boundaries, old_excluded) = find_top_level_boundaries(old);
        let (new_boundaries, new_excluded) = find_top_level_boundaries(new);
        if !old_boundaries.is_empty() && !new_boundaries.is_empty() {
            let old_ids: AHashMap<&str, &Boundary> =
                old_boundaries.iter().map(|b| (b.id.as_str(), b)).collect();
            for nb in &new_boundaries {
                if let Some(ob) = old_ids.get(nb.id.as_str()) {
                    pair(
                        old.subslice(ob.open + 1, ob.close),
                        new.subslice(nb.open + 1, nb.close),
                        old_off + ob.open + 1,
                        new_off + nb.open + 1,
                        out,
                    );
                }
            }
        }

        let mut old_nb: Vec<(usize, OC::Node)> = Vec::with_capacity(old.len());
        for (i, &excl) in old_excluded.iter().enumerate() {
            if !excl {
                if let Some(n) = old.get(i) {
                    old_nb.push((old_off + i, n));
                }
            }
        }
        let mut new_nb: Vec<(usize, NC::Node)> = Vec::with_capacity(new.len());
        for (i, &excl) in new_excluded.iter().enumerate() {
            if !excl {
                if let Some(n) = new.get(i) {
                    new_nb.push((new_off + i, n));
                }
            }
        }
        let keyed = new_nb.iter().any(|(_, n)| n.key().is_some());
        let mut ignored = false;
        let mut ids: AHashSet<&str> = AHashSet::new();
        for (_, n) in &old_nb {
            if is_ignored(*n) {
                ignored = true;
                ids.extend(html_id(*n));
            }
        }
        for (_, n) in &new_nb {
            if is_ignored(*n) {
                ignored = true;
                ids.extend(html_id(*n));
            }
        }
        if !keyed && !ignored {
            out.extend(old_nb.iter().zip(&new_nb).map(|(o, n)| (o.0, n.0)));
            return;
        }
        // Own small keys only when keyed/ignored so `'a` and `'b` stay decoupled.
        #[derive(Clone, PartialEq, Eq, Hash)]
        enum OwnedKey {
            Key(String),
            IgnoredId(String),
            IgnoredTag(String),
        }
        let make_key = |k: Option<&str>, id: Option<&str>, ign: bool, tag: &str| {
            if let Some(k) = k {
                return keyed.then(|| OwnedKey::Key(k.to_string()));
            }
            if !ignored {
                return None;
            }
            match id {
                Some(id) => ids
                    .contains(id)
                    .then(|| OwnedKey::IgnoredId(id.to_string())),
                None => ign.then(|| OwnedKey::IgnoredTag(tag.to_string())),
            }
        };
        let mut old_keys: Vec<Option<OwnedKey>> = old_nb
            .iter()
            .map(|(_, n)| make_key(n.key(), html_id(*n), is_ignored(*n), n.tag()))
            .collect();
        let mut new_keys: Vec<Option<OwnedKey>> = new_nb
            .iter()
            .map(|(_, n)| make_key(n.key(), html_id(*n), is_ignored(*n), n.tag()))
            .collect();
        let mut repeated: AHashSet<OwnedKey> = AHashSet::new();
        let mut old_at: AHashMap<OwnedKey, usize> = AHashMap::with_capacity(old_keys.len());
        for (pos, k) in old_keys.iter().enumerate() {
            if let Some(k) = k {
                if old_at.insert(k.clone(), pos).is_some() {
                    repeated.insert(k.clone());
                }
            }
        }
        let mut new_at: AHashMap<OwnedKey, usize> = AHashMap::with_capacity(new_keys.len());
        for (pos, k) in new_keys.iter().enumerate() {
            if let Some(k) = k {
                if new_at.insert(k.clone(), pos).is_some() {
                    repeated.insert(k.clone());
                }
            }
        }
        if ignored || !repeated.is_empty() {
            let unusable = |k: &OwnedKey| {
                repeated.contains(k)
                    || !(matches!(k, OwnedKey::Key(_))
                        || (old_at.contains_key(k) && new_at.contains_key(k)))
            };
            for list in [&mut old_keys, &mut new_keys] {
                for slot in list.iter_mut() {
                    if slot.as_ref().is_some_and(&unusable) {
                        *slot = None;
                    }
                }
            }
            old_at.retain(|k, pos| old_keys[*pos].as_ref() == Some(k));
            new_at.retain(|k, pos| new_keys[*pos].as_ref() == Some(k));
        }
        let by_ignore = ignored && new_at.keys().any(|k| !matches!(k, OwnedKey::Key(_)));
        if !(keyed || by_ignore) {
            out.extend(old_nb.iter().zip(&new_nb).map(|(o, n)| (o.0, n.0)));
            return;
        }
        for (np, k) in new_keys.iter().enumerate() {
            if let Some(k) = k {
                if let Some(&op) = old_at.get(k) {
                    out.push((old_nb[op].0, new_nb[np].0));
                }
            }
        }
        let old_u = (0..old_keys.len()).filter(|&p| old_keys[p].is_none());
        let new_u = (0..new_keys.len()).filter(|&p| new_keys[p].is_none());
        for (op, np) in old_u.zip(new_u) {
            out.push((old_nb[op].0, new_nb[np].0));
        }
    }
    let mut out = Vec::with_capacity(new.len().min(old.len()));
    pair(old, new, 0, 0, &mut out);
    out
}

/// The children of `new` that continue a child of `old`, as `(old, new)` indices.
fn pair_children<'a, OC: TreeChildren<'a>, NC: TreeChildren<'a>>(old: OC, new: NC) -> Pairs {
    fn pair<'a, OC: TreeChildren<'a>, NC: TreeChildren<'a>>(
        old: OC,
        new: NC,
        old_off: usize,
        new_off: usize,
        out: &mut Pairs,
    ) {
        let (old_boundaries, old_excluded) = find_top_level_boundaries(old);
        let (new_boundaries, new_excluded) = find_top_level_boundaries(new);
        if !old_boundaries.is_empty() && !new_boundaries.is_empty() {
            let old_ids: AHashMap<&str, &Boundary> =
                old_boundaries.iter().map(|b| (b.id.as_str(), b)).collect();
            for nb in &new_boundaries {
                if let Some(ob) = old_ids.get(nb.id.as_str()) {
                    pair(
                        old.subslice(ob.open + 1, ob.close),
                        new.subslice(nb.open + 1, nb.close),
                        old_off + ob.open + 1,
                        new_off + nb.open + 1,
                        out,
                    );
                }
            }
        }

        let mut old_nb: Vec<(usize, OC::Node)> = Vec::with_capacity(old.len());
        for (i, &excl) in old_excluded.iter().enumerate() {
            if !excl {
                if let Some(n) = old.get(i) {
                    old_nb.push((old_off + i, n));
                }
            }
        }
        let mut new_nb: Vec<(usize, NC::Node)> = Vec::with_capacity(new.len());
        for (i, &excl) in new_excluded.iter().enumerate() {
            if !excl {
                if let Some(n) = new.get(i) {
                    new_nb.push((new_off + i, n));
                }
            }
        }
        match SiblingKeys::of(&old_nb, &new_nb) {
            Some(keys) => out.extend(
                keys.matched()
                    .into_iter()
                    .chain(keys.positional())
                    .map(|(op, np)| (old_nb[op].0, new_nb[np].0)),
            ),
            None => out.extend(old_nb.iter().zip(&new_nb).map(|(o, n)| (o.0, n.0))),
        }
    }
    let mut out = Vec::with_capacity(new.len().min(old.len()));
    pair(old, new, 0, 0, &mut out);
    out
}

#[cfg(test)]
mod arena_parity_tests {
    use super::*;
    use crate::arena::{StaticVdomTable, VdomArena};
    use crate::{parse_html_continue_with_namespace, parse_html_with_namespace};

    fn assert_diff_parity(old_html: &str, new_html: &str, static_chunks: &[&str]) {
        let (old_vnode, old_ns) = parse_html_with_namespace(old_html).expect("parse old");
        let (mut new_vnode_ref, new_ns) =
            parse_html_continue_with_namespace(new_html).expect("parse new");
        assert_eq!(old_ns, new_ns);

        let shared = StaticVdomTable::from_static_chunks(static_chunks);
        let old_arena = VdomArena::from_vnode_shared(&old_vnode, Some(shared.clone()));
        let new_arena = VdomArena::from_vnode_shared(&new_vnode_ref, Some(shared));

        let expected = diff_nodes_in(&old_vnode, &new_vnode_ref, &[], Some(new_ns));
        let via_arena_vnode = diff_arena_vs_vnode_in(&old_arena, &new_vnode_ref, &[], Some(new_ns));
        let via_arenas = diff_arenas_in(&old_arena, &new_arena, &[], Some(new_ns));

        let exp_json = serde_json::to_string(&expected).expect("json");
        assert_eq!(
            serde_json::to_string(&via_arena_vnode).expect("json"),
            exp_json,
            "diff_arena_vs_vnode_in mismatch"
        );
        assert_eq!(
            serde_json::to_string(&via_arenas).expect("json"),
            exp_json,
            "diff_arenas_in mismatch"
        );

        let mut new_vnode_arena = new_vnode_ref.clone();
        sync_ids(&old_vnode, &mut new_vnode_ref);
        sync_ids_from_arena(&old_arena, &mut new_vnode_arena);
        assert_eq!(
            new_vnode_arena, new_vnode_ref,
            "sync_ids_from_arena mismatch"
        );
    }

    #[test]
    fn arena_diff_matches_vnode_diff_across_complex_mutations() {
        let static_card = r#"<section class="card card--wide"><h2 class="title">Header</h2><p class="body">Static content long enough to share across views.</p></section>"#;
        let old = format!(
            r#"<div dj-root class="a" data-old="1"><p>Count: 1</p>{static_card}<!--dj-if id="if-1"--><span>yes</span><!--/dj-if--><ul dj-virtual><li dj-key="k1">One</li><li dj-key="k2">Two</li><li dj-key="k3">Three</li></ul><div id="ig" dj-update="ignore"><b>keep</b></div></div>"#
        );
        let new = format!(
            r#"<div dj-root class="b" data-new="2"><p>Count: 2</p>{static_card}<!--dj-if id="if-2"--><em>alt</em><!--/dj-if--><ul dj-virtual><li dj-key="k3">Three!</li><li dj-key="k1">One</li><li dj-key="k4">Four</li></ul><div id="ig" dj-update="ignore"><b>changed</b></div></div>"#
        );
        assert_diff_parity(&old, &new, &[static_card]);
    }
}
