//! Virtual DOM diffing.
//!
//! Computes a minimal `Vec<Patch>` transforming an OLD `VNode` tree into a NEW
//! one, and a companion `sync_ids` pass that carries stable `djust_id`s forward
//! from the old tree onto the new tree after a render.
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
//!
//! In scope: [`crate::Patch`], [`crate::VNode`],
//! [`crate::lis::longest_increasing_subsequence`], the `vdom_trace!` macro,
//! and `ahash` maps.

use crate::lis::longest_increasing_subsequence;
use crate::vdom_trace;
use crate::{ChildContext, Namespace, Patch, VNode};
use ahash::{AHashMap, AHashSet};

// ============================================================================
// dj-if boundary marker helpers
// ============================================================================

/// If `node` is a dj-if OPEN marker (`<!--dj-if id="X"-->`), return its
/// boundary id `X`. A bare `<!--dj-if-->` legacy placeholder (no id) is NOT a
/// keyed boundary and returns `None`.
fn dj_if_open_id(node: &VNode) -> Option<String> {
    if !node.is_comment() {
        return None;
    }
    let text = node.text.as_deref()?;
    let trimmed = text.trim();
    // Must be `dj-if` followed by whitespace (space/tab), then an id="..." attr.
    let after = trimmed.strip_prefix("dj-if")?;
    if !after.starts_with(' ') && !after.starts_with('\t') {
        return None;
    }
    // Extract id="..." value.
    let key = "id=\"";
    let start = after.find(key)? + key.len();
    let rest = &after[start..];
    let end = rest.find('"')?;
    Some(rest[..end].to_string())
}

/// True if `node` is a dj-if CLOSE marker (`<!--/dj-if-->`).
fn is_dj_if_close(node: &VNode) -> bool {
    node.is_comment() && node.text.as_deref().map(|t| t.trim()) == Some("/dj-if")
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
fn find_top_level_boundaries(children: &[VNode]) -> (Vec<Boundary>, Vec<bool>) {
    let mut boundaries = Vec::new();
    let mut excluded = vec![false; children.len()];
    let mut i = 0;
    while i < children.len() {
        if let Some(id) = dj_if_open_id(&children[i]) {
            // Find matching close via depth counting.
            let mut depth = 1usize;
            let mut j = i + 1;
            let mut close = None;
            while j < children.len() {
                if dj_if_open_id(&children[j]).is_some() {
                    depth += 1;
                } else if is_dj_if_close(&children[j]) {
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

/// Count how many NON-boundary siblings precede the local index `open`.
///
/// `excluded` is the mask from [`find_top_level_boundaries`] (index `k` is
/// `true` when it falls inside ANY boundary marker span). This collapses the
/// boundary spans so that a boundary's "significant position" is measured
/// against its real (non-marker) siblings ONLY — not the absolute child
/// index, which shifts whenever an EARLIER boundary body fills/empties
/// (#1826). Two renders that keep the same non-boundary neighborhood around a
/// boundary yield the same count even if an earlier sibling boundary changed
/// span length.
fn non_boundary_count_before(excluded: &[bool], open: usize) -> usize {
    (0..open).filter(|&k| !excluded[k]).count()
}

/// Serialize a boundary's full marker-pair span (open..=close, inclusive) to
/// HTML for `InsertSubtree.html`.
///
/// The client parses the payload as children of the boundary's real parent,
/// in that parent's namespace (an `<svg>` or `<math>` wrapper inside a
/// `<template>`), so each node is written as the page writes it
/// ([`VNode::to_html_for_client`]). `kids` is how the real parent places its
/// children (`None` when not known: raw-text content is then escaped).
fn serialize_boundary_html(
    children: &[VNode],
    open: usize,
    close: usize,
    kids: Option<ChildContext>,
) -> String {
    let mut html = String::new();
    for child in &children[open..=close] {
        html.push_str(&child.to_html_for_client(kids));
    }
    html
}

// ============================================================================
// Node kind compatibility
// ============================================================================

/// Two nodes are "compatible" for positional pairing when they are either both
/// comments or both non-comments. A comment vs non-comment pairing is handled
/// as remove + insert (so a legacy `<!--dj-if-->` placeholder being replaced by
/// a real element emits InsertChild/RemoveChild, not Replace — #295).
fn positionally_compatible(a: &VNode, b: &VNode) -> bool {
    a.is_comment() == b.is_comment()
}

// ============================================================================
// dj-update="ignore" elements
// ============================================================================

/// Is `node` a `dj-update="ignore"` element: one whose content belongs to the
/// client once it is on the page?
fn is_ignored(node: &VNode) -> bool {
    node.attrs.get("dj-update").map(String::as_str) == Some("ignore")
}

/// The `id` attribute of `node`, when it has a non-empty one.
fn html_id(node: &VNode) -> Option<&str> {
    node.attrs
        .get("id")
        .map(String::as_str)
        .filter(|id| !id.is_empty())
}

/// Were `old` and `new` paired although one is a `dj-update="ignore"` element
/// and they are not the SAME element (another key or `id`)?
///
/// The page may hold anything inside an ignored element, so its content can
/// neither be kept for another element nor be patched into another one's: such
/// a pair is replaced whole.
fn is_other_ignored_element(old: &VNode, new: &VNode) -> bool {
    (is_ignored(old) || is_ignored(new)) && (old.key != new.key || html_id(old) != html_id(new))
}

/// Does `new` keep the content the page has for `old`: is it the same
/// `dj-update="ignore"` element, ignored in both renders?
///
/// Not when only `new` is ignored: the page then still holds what the server
/// rendered last, and the first ignored render has to be delivered.
fn keeps_ignored_content(old: &VNode, new: &VNode) -> bool {
    old.tag == new.tag && is_ignored(old) && is_ignored(new) && !is_other_ignored_element(old, new)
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
///
/// Elements are paired exactly as [`diff_nodes`] and [`sync_ids`] pair them,
/// so an ignored element never takes over the content of a neighbour.
pub fn kept_ignores(old: &VNode, new: &VNode) -> Vec<KeptIgnore> {
    // The common page has no ignored element: one walk, no pairing.
    fn mark(node: &VNode, holders: &mut AHashSet<*const VNode>) -> bool {
        let mut found = is_ignored(node);
        if !found {
            for child in &node.children {
                found |= mark(child, holders);
            }
        }
        if found {
            holders.insert(node);
        }
        found
    }
    fn walk(
        old: &VNode,
        new: &VNode,
        holders: &AHashSet<*const VNode>,
        at: &mut KeptIgnore,
        out: &mut Vec<KeptIgnore>,
    ) {
        if old.tag != new.tag || is_other_ignored_element(old, new) {
            return;
        }
        if is_ignored(new) {
            if keeps_ignored_content(old, new) {
                out.push(at.clone());
            }
            return;
        }
        for (oi, ni) in pair_children(&old.children, &new.children) {
            let child = &new.children[ni];
            if holders.contains(&(child as *const VNode)) {
                at.old_path.push(oi);
                at.new_path.push(ni);
                walk(&old.children[oi], child, holders, at, out);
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

/// What a sibling is matched by across two renders.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
enum SiblingKey<'a> {
    /// The node's own key (`dj-key` / `data-key`).
    Key(&'a str),
    /// The `id` of an element that is `dj-update="ignore"` in either render.
    IgnoredId(&'a str),
    /// The tag of the only ignored element of that tag without an `id`.
    IgnoredTag(&'a str),
}

/// The keys two sibling lists are matched by, indexed by list position.
struct SiblingKeys<'a> {
    old: Vec<Option<SiblingKey<'a>>>,
    new: Vec<Option<SiblingKey<'a>>>,
    old_at: AHashMap<SiblingKey<'a>, usize>,
    new_at: AHashMap<SiblingKey<'a>, usize>,
    /// Is an ignored element matched by its `id` or tag?
    by_ignore: bool,
}

/// `(old, new)` list positions that pair up.
type Pairs = Vec<(usize, usize)>;

impl<'a> SiblingKeys<'a> {
    /// `None` when nothing is keyed: the lists then pair by position.
    ///
    /// A key appearing more than once on either side is ambiguous and is not
    /// used. An ignored element is matched by its `id` (else by being the only
    /// one of its tag), so a sibling that comes or goes before it does not pair
    /// it with another element; only when both lists hold it, and otherwise it
    /// pairs by position like any unkeyed sibling.
    fn of(old: &[(usize, &'a VNode)], new: &[(usize, &'a VNode)]) -> Option<Self> {
        let keyed = new.iter().any(|(_, n)| n.key.is_some());
        let mut ignored = false;
        let mut ids: AHashSet<&str> = AHashSet::new();
        for (_, n) in old.iter().chain(new) {
            if is_ignored(n) {
                ignored = true;
                ids.extend(html_id(n));
            }
        }
        if !keyed && !ignored {
            return None;
        }
        let key = |n: &'a VNode| -> Option<SiblingKey<'a>> {
            if let Some(key) = n.key.as_deref() {
                return keyed.then_some(SiblingKey::Key(key));
            }
            if !ignored {
                return None;
            }
            match html_id(n) {
                Some(id) => ids.contains(id).then_some(SiblingKey::IgnoredId(id)),
                None => is_ignored(n).then_some(SiblingKey::IgnoredTag(&n.tag)),
            }
        };
        let mut old_keys: Vec<Option<SiblingKey>> = old.iter().map(|(_, n)| key(n)).collect();
        let mut new_keys: Vec<Option<SiblingKey>> = new.iter().map(|(_, n)| key(n)).collect();

        let mut repeated: AHashSet<SiblingKey> = AHashSet::new();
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
            let unusable = |key: &SiblingKey| {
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

    /// Siblings matched by key, in NEW order.
    fn matched(&self) -> Pairs {
        self.new
            .iter()
            .enumerate()
            .filter_map(|(np, key)| Some((*self.old_at.get(&(*key)?)?, np)))
            .collect()
    }

    /// The siblings without a usable key, paired in relative order.
    fn positional(&self) -> Pairs {
        fn unkeyed<'k>(keys: &'k [Option<SiblingKey>]) -> impl Iterator<Item = usize> + 'k {
            (0..keys.len()).filter(|&pos| keys[pos].is_none())
        }
        unkeyed(&self.old).zip(unkeyed(&self.new)).collect()
    }
}

/// The siblings that stay where they are when `parent`'s children are patched,
/// as NEW child indices (a boundary by its open marker's).
///
/// The patches place everything else by final index among the children that are
/// left in place, so those must already be in final order relative to EACH
/// OTHER: keyed rows, unkeyed siblings and `{% if %}` blocks together. Choosing
/// them for each kind on its own left a block between the wrong two rows. Each
/// unit is `(new index, old index)`.
fn siblings_left_in_place(mut units: Vec<(usize, usize)>) -> AHashSet<usize> {
    units.sort_unstable();
    let old_order: Vec<usize> = units.iter().map(|&(_, old)| old).collect();
    longest_increasing_subsequence(&old_order)
        .into_iter()
        .map(|i| units[i].0)
        .collect()
}

/// The namespace of `child` under a parent placing children as `kids`.
fn child_ns(kids: Option<ChildContext>, child: &VNode) -> Option<Namespace> {
    kids.map(|kids| kids.child_namespace(child))
}

// ============================================================================
// Public: diff_nodes
// ============================================================================

/// True when this parent is a client-windowed `[dj-virtual]` container, whose
/// children get KEY-addressed splice ops (ADR-026). Unconditional since 2.0,
/// which removed the `virtual_keyed_ops` kill switch.
fn emits_virtual_ops(parent: &VNode) -> bool {
    parent.attrs.contains_key("dj-virtual")
}

/// The patches transforming `old` into `new` (see the section note above).
///
/// The namespace of `new` is not known here, so an `InsertSubtree` payload is
/// serialized as text out of context; [`diff_nodes_in`] takes it.
pub fn diff_nodes(old: &VNode, new: &VNode, path: &[usize]) -> Vec<Patch> {
    diff_nodes_in(old, new, path, None)
}

/// [`diff_nodes`] where `ns` is the namespace of the element `new` (`None`
/// when not known; see [`crate::namespace_at_path`]).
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

/// `ns`: the namespace of `new` when it is an element, if known. `pid`: the
/// djust_id of the parent `old` sits in, when known; a `SetText` carries it
/// with the node's index so the client resolves the text node by id (#4001).
fn diff_node_into(
    old: &VNode,
    new: &VNode,
    path: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    ns: Option<Namespace>,
) {
    // Tag mismatch (including #text vs element, element vs #text) -> Replace.
    // So is an ignored element paired with another element.
    if old.tag != new.tag || is_other_ignored_element(old, new) {
        vdom_trace!("Replace at {:?}: <{}> -> <{}>", path, old.tag, new.tag);
        out.push(Patch::Replace {
            path: path.to_vec(),
            d: Option::map(old.djust_id.clone(), String::from),
            node: new.clone(),
        });
        return;
    }

    // Text / comment nodes: compare text content.
    if new.is_text() || new.is_comment() {
        if old.text != new.text {
            // The parent's dj-id plus this node's index in it (#4001); only
            // together, and only when the parent has an id to look up.
            let (parent_d, index) = match (pid, path.last()) {
                (Some(pid), Some(&index)) => (Some(pid.to_string()), Some(index)),
                _ => (None, None),
            };
            out.push(Patch::SetText {
                path: path.to_vec(),
                d: Option::map(old.djust_id.clone(), String::from),
                text: String::from(new.text.clone().unwrap_or_default()),
                parent_d,
                index,
            });
        }
        return;
    }

    // Same-tag element: diff attributes on this node first (so survivor
    // mutations precede child removals in the emitted Vec — #1420 ordering).
    diff_attrs(old, new, path, out);

    // dj-update="ignore": the new node's interior is preserved verbatim from
    // the old render (server splices old children in before diffing). Emit no
    // child patches — the subtree is treated as unchanged. (#1252 / #1417)
    // An element that was not ignored until now is diffed: the content of its
    // first ignored render has to reach the page.
    if keeps_ignored_content(old, new) {
        return;
    }

    // data-djust-replace: clear-and-fill the children wholesale.
    if old.attrs.contains_key("data-djust-replace") && new.attrs.contains_key("data-djust-replace")
    {
        diff_children_replace_mode(old, new, path, out);
        return;
    }

    // General child reconciliation (handles dj-if boundaries + keyed/unkeyed).
    diff_children(
        &old.children,
        &new.children,
        0,
        0,
        path,
        old.djust_id.as_deref(),
        out,
        // The NEW tree is authoritative for what this container is now.
        emits_virtual_ops(new),
        ns.map(|ns| ns.children_of(new)),
    );
}

// ============================================================================
// Attribute diff
// ============================================================================

fn diff_attrs(old: &VNode, new: &VNode, path: &[usize], out: &mut Vec<Patch>) {
    // Both sides are sorted by name (`Attrs`), so one merge walk finds what
    // was set and what was removed. The patches keep their order: every
    // SetAttr in name order, then every RemoveAttr in name order.
    use std::cmp::Ordering;
    let d = || old.djust_id.as_deref().map(String::from);
    let (old_pairs, new_pairs) = (old.attrs.as_slice(), new.attrs.as_slice());
    let mut removed: Vec<&String> = Vec::new();
    let (mut i, mut j) = (0, 0);
    while i < old_pairs.len() || j < new_pairs.len() {
        let order = match (old_pairs.get(i), new_pairs.get(j)) {
            (Some((ok, _)), Some((nk, _))) => ok.cmp(nk),
            (Some(_), None) => Ordering::Less,
            _ => Ordering::Greater,
        };
        match order {
            // Only in the old tree: removed, unless it is the id artifact
            // or a dj-* event binding (client-side handlers never go).
            Ordering::Less => {
                let key = &old_pairs[i].0;
                if !key.starts_with("dj-") {
                    removed.push(key);
                }
                i += 1;
            }
            // New, or changed. `dj-id` is an id artifact, never diffed as
            // a normal attribute.
            Ordering::Greater | Ordering::Equal => {
                let (key, new_val) = &new_pairs[j];
                let unchanged = order == Ordering::Equal && old_pairs[i].1 == *new_val;
                if key != "dj-id" && !unchanged {
                    out.push(Patch::SetAttr {
                        path: path.to_vec(),
                        d: d(),
                        key: key.clone(),
                        value: new_val.clone(),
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
            key: key.clone(),
        });
    }
}

// ============================================================================
// data-djust-replace mode
// ============================================================================

fn diff_children_replace_mode(old: &VNode, new: &VNode, path: &[usize], out: &mut Vec<Patch>) {
    let d = old.djust_id.clone();
    // Remove all old children, descending index (so earlier indices stay valid).
    for i in (0..old.children.len()).rev() {
        out.push(Patch::RemoveChild {
            path: path.to_vec(),
            d: Option::map(d.clone(), String::from),
            index: i,
            child_d: Option::map(old.children[i].djust_id.clone(), String::from),
        });
    }
    // Insert all new children, ascending index.
    for (i, child) in new.children.iter().enumerate() {
        out.push(Patch::InsertChild {
            path: path.to_vec(),
            d: Option::map(d.clone(), String::from),
            index: i,
            node: child.clone(),
            ref_d: None,
        });
    }
}

// ============================================================================
// Child reconciliation (dj-if boundaries + keyed/unkeyed)
// ============================================================================

/// Reconcile two children slices. `old`/`new` are slices; `old_off`/`new_off`
/// are the ABSOLUTE indices of `old[0]`/`new[0]` within the diff parent's full
/// children vector (so emitted indices/paths are parent-absolute even when this
/// is a recursive call over a dj-if boundary body). `ppath` is the parent's
/// path; `pid` the parent's djust_id.
#[allow(clippy::too_many_arguments)]
fn diff_children(
    old: &[VNode],
    new: &[VNode],
    old_off: usize,
    new_off: usize,
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    // virtual_parent: true when the PARENT is a `[dj-virtual]` container and
    // the ADR-026 flag is on — its children are a client-side window, so
    // index-addressed ops are meaningless and keyed splice ops are emitted.
    virtual_parent: bool,
    // How the parent places its children (their namespaces), if known.
    kids: Option<ChildContext>,
) {
    let (old_boundaries, old_excluded) = find_top_level_boundaries(old);
    let (new_boundaries, new_excluded) = find_top_level_boundaries(new);
    let old_nb: Vec<(usize, &VNode)> = old
        .iter()
        .enumerate()
        .filter(|(i, _)| !old_excluded[*i])
        .map(|(i, n)| (old_off + i, n))
        .collect();
    let new_nb: Vec<(usize, &VNode)> = new
        .iter()
        .enumerate()
        .filter(|(i, _)| !new_excluded[*i])
        .map(|(i, n)| (new_off + i, n))
        .collect();

    // A [dj-virtual] parent addresses its rows by key and has no use for these.
    let keys = (!virtual_parent)
        .then(|| SiblingKeys::of(&old_nb, &new_nb))
        .flatten();
    // Keyed siblings around `{% if %}` blocks, or around an ignored element
    // (moving that reloads an iframe in it): one choice of what stays in place.
    // Unkeyed siblings never move, so there the count/ordinal rule below is
    // exact; a list without blocks has its own rule in `reconcile_keyed`.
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

    // --- Boundary matching by id ---
    if !old_boundaries.is_empty() || !new_boundaries.is_empty() {
        let new_ids: AHashMap<&str, &Boundary> =
            new_boundaries.iter().map(|b| (b.id.as_str(), b)).collect();
        let old_ids: AHashMap<&str, &Boundary> =
            old_boundaries.iter().map(|b| (b.id.as_str(), b)).collect();
        // Ordinal of each NEW boundary among same-level boundaries (its index
        // in `new_boundaries`). Paired with the non-boundary-sibling count to
        // decide MoveSubtree by RELATIVE position (#1826).
        let new_ordinals: AHashMap<&str, usize> = new_boundaries
            .iter()
            .enumerate()
            .map(|(i, b)| (b.id.as_str(), i))
            .collect();

        for (old_ordinal, ob) in old_boundaries.iter().enumerate() {
            if let Some(nb) = new_ids.get(ob.id.as_str()) {
                // Matched in both. Emit MoveSubtree to relocate the id-less
                // marker span ONLY when the boundary actually repositioned
                // relative to its real (non-marker) siblings — a plain
                // MoveChild can't target the markers (#1666). Then recurse
                // into the body.
                //
                // #1826: the decision must NOT use the absolute child offset
                // (`old_off + ob.open` vs `new_off + nb.open`). Filling an
                // EARLIER empty dj-if body inserts nodes that shift the
                // absolute index of every LATER boundary even though those
                // boundaries did NOT move relative to their siblings — which
                // emitted spurious MoveSubtree ops the client couldn't pair
                // (`close marker not found`). Instead key on (count of
                // non-boundary siblings before the boundary, ordinal among
                // same-level boundaries): both are invariant to a sibling
                // boundary's span-length change, so only a GENUINE reposition
                // (a real element inserted/removed before the boundary, or a
                // boundary reorder) flips the key and emits the move.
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
                        // The move TARGET stays the absolute new index — only
                        // the move DECISION was wrong, not this value.
                        index: new_off + nb.open,
                    });
                }
                // Matched in both -> recurse into the body slice.
                let old_body = &old[ob.open + 1..ob.close];
                let new_body = &new[nb.open + 1..nb.close];
                diff_children(
                    old_body,
                    new_body,
                    old_off + ob.open + 1,
                    new_off + nb.open + 1,
                    ppath,
                    pid,
                    out,
                    // A dj-if body lives INSIDE this parent, so it inherits
                    // the parent's virtual-ness.
                    virtual_parent,
                    kids,
                );
            } else {
                // Old-only -> RemoveSubtree.
                out.push(Patch::RemoveSubtree { id: ob.id.clone() });
            }
        }
        for nb in &new_boundaries {
            if !old_ids.contains_key(nb.id.as_str()) {
                // New-only -> InsertSubtree.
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

    // --- Non-boundary sibling reconciliation ---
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

/// Reconcile the children of a `[dj-virtual]` parent: KEY-addressed ops when
/// they can express the change, else (with a warning) the plain reconcilers.
fn reconcile_virtual(
    old_nb: &[(usize, &VNode)],
    new_nb: &[(usize, &VNode)],
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    kids: Option<ChildContext>,
) {
    // A [dj-virtual] parent gets KEY-addressed ops (ADR-026): its children on
    // the client are only the visible window, so an index means different
    // things on the two sides.
    //
    // The gate is the PARENT, not whether a child is keyed. Gating on the
    // children let two shapes escape to the index-addressed path: an EMPTY new
    // list (clear the feed, a filter matching nothing) and an all-unkeyed new
    // list — both of which then emit RemoveChild/InsertChild against a windowed
    // container, which is the exact failure this exists to remove. "Clear the
    // list" is about the most common operation a feed has.
    let Some(reason) = virtual_keyed_unsupported(old_nb, new_nb) else {
        reconcile_virtual_keyed(old_nb, new_nb, ppath, pid, out, kids);
        return;
    };
    // Key-addressed ops cannot express this change, so fall back to the plain
    // reconcilers — which handle both cases explicitly and warn — rather than
    // silently dropping it. The fallback still emits index-addressed ops, which
    // is wrong for a windowed container; that is why this warns rather than
    // passing quietly.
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

/// Reconcile a `[dj-virtual]` parent's keyed children into KEY-addressed
/// splice ops (ADR-026, #2017 items 2-4).
///
/// Uses the same LIS minimisation as `reconcile_keyed`, and for a reason that
/// is easy to get wrong: the FIRST version of this skipped LIS, arguing that
/// the client applies these to an item pool where a move is an array splice
/// rather than a DOM operation, so extra moves are cheap. That reasoning was
/// about the wrong cost. Without LIS every surviving key gets a move, so a
/// single append to a 50-item list emitted 50 moves — and on the 10k-row feeds
/// `dj-virtual` exists for, one append would emit 10k ops. The binding cost is
/// WIRE SIZE, not DOM mutations, and O(n) ops per patch defeats the purpose of
/// virtualising at all.
/// Why `reconcile_virtual_keyed` cannot handle these children, if it cannot.
///
/// Key-addressed ops address a row by its key and anchor it to a neighbour's
/// key. Two shapes are unrepresentable in that scheme, and both are silent
/// data loss if the reconciler is handed them anyway:
///
/// - **An unkeyed child** has no address at all, so every change to it —
///   content, insertion, removal — is invisible. `reconcile_keyed` handles
///   this case at length (a positional group, LIS disabled, a DJE-050
///   warning); this reconciler had none of it.
/// - **A duplicate key** makes `before_key` ambiguous: two rows answer to the
///   same anchor. `reconcile_keyed` demotes ambiguous keys to positional
///   diffing and warns DJE-051; here they would collapse in a hash set and the
///   extra row would simply never appear (or never leave).
fn virtual_keyed_unsupported(
    old_nb: &[(usize, &VNode)],
    new_nb: &[(usize, &VNode)],
) -> Option<&'static str> {
    if new_nb.iter().any(|(_, n)| n.key.is_none()) || old_nb.iter().any(|(_, n)| n.key.is_none()) {
        return Some("include a child with no dj-key");
    }
    for list in [old_nb, new_nb] {
        let mut seen: AHashSet<&str> = AHashSet::new();
        for (_, n) in list.iter() {
            if let Some(k) = n.key.as_deref() {
                if !seen.insert(k) {
                    return Some("include a duplicate dj-key");
                }
            }
        }
    }
    None
}

fn reconcile_virtual_keyed(
    old_nb: &[(usize, &VNode)],
    new_nb: &[(usize, &VNode)],
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    kids: Option<ChildContext>,
) {
    // Old positions by key, so a surviving key can be located in old-order.
    let mut old_pos: AHashMap<&str, usize> = AHashMap::new();
    for (i, (_, n)) in old_nb.iter().enumerate() {
        if let Some(k) = n.key.as_deref() {
            // First occurrence wins; duplicate keys are ambiguous and are
            // reported separately by the shared `ambiguous_keys` warning.
            old_pos.entry(k).or_insert(i);
        }
    }

    // (position within this vec, ABSOLUTE index in new_nb, key, node).
    // The absolute index is what a child path must use: the filtered position
    // diverges from it the moment an unkeyed sibling precedes a keyed one, and
    // a content patch built from the wrong one rewrites the WRONG child. The
    // gate above rejects unkeyed children, so today they cannot diverge — this
    // carries both anyway rather than depending on a caller's invariant.
    let new_keyed: Vec<(usize, usize, &str, &VNode)> = new_nb
        .iter()
        .filter_map(|(abs, n)| n.key.as_deref().map(|k| (*abs, k, *n)))
        .enumerate()
        .map(|(i, (abs, k, n))| (i, abs, k, n))
        .collect();

    // Removals: an old key with no counterpart in the new list.
    let new_key_set: AHashSet<&str> = new_keyed.iter().map(|(_, _, k, _)| *k).collect();
    for (_, n) in old_nb.iter() {
        if let Some(k) = n.key.as_deref() {
            if !new_key_set.contains(k) {
                out.push(Patch::VirtualRemove {
                    path: ppath.to_vec(),
                    d: pid.map(|s| s.to_string()),
                    key: k.to_string(),
                });
            }
        }
    }

    // Survivors in NEW order, carrying their OLD index. Their old-index
    // sequence is what the LIS runs over: the increasing subsequence is
    // already in relative order and needs no move.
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

    // Content updates for survivors. Without this a surviving row's text
    // change emits NOTHING for a [dj-virtual] parent — the structural ops
    // below only reposition. `reconcile_keyed` recurses for every matched
    // pair (step 3) and this must too; emitted BEFORE the structural ops to
    // match that function's phase ordering.
    for (_, _abs, key, new_node) in new_keyed.iter() {
        let Some(oi) = old_pos.get(*key) else {
            continue;
        };
        let (_, old_node) = old_nb[*oi];
        // Diff against an EMPTY base path, so the inner patches are relative
        // to the row's own root, and wrap them in a key-addressed op (#2136).
        //
        // These used to be emitted as ordinary patches whose path was the
        // item's ABSOLUTE index. For a windowed container that index is
        // meaningless — it counts ITEMS while the DOM holds only the visible
        // window — and the patches carry no dj-id (text nodes have none), so
        // they resolved purely positionally. Measured against a real mounted
        // list: editing row `k0` after a scroll silently rewrote `k7`, with
        // applyPatches returning true and no warning.
        //
        // Key-addressed, the client finds the row in the POOL, which is also
        // what makes an OFF-WINDOW update land — the row is detached, and
        // mutating a detached node is fine.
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
                key: (*key).to_string(),
                patches: inner,
            });
        }
    }

    // Structural ops, walked in REVERSE new order. `before_key` names the NEXT
    // new sibling, so that anchor must already be in place when the op is
    // applied — which reverse order guarantees and forward order does not.
    // Forward, prepending [x, y] onto [a, b] emits "insert x before y" while y
    // is still absent: the client cannot find the anchor, falls back to the
    // tail, and the list ends up y,a,b,x instead of x,y,a,b.
    for (i, _, key, node) in new_keyed.iter().rev() {
        let before_key = new_keyed.get(i + 1).map(|(_, _, k, _)| (*k).to_string());

        if old_pos.contains_key(*key) {
            // Survivor: emit a move ONLY if it is outside the stable run.
            if !stable.contains(*key) {
                out.push(Patch::VirtualMove {
                    path: ppath.to_vec(),
                    d: pid.map(|s| s.to_string()),
                    key: (*key).to_string(),
                    before_key,
                });
            }
        } else {
            out.push(Patch::VirtualInsert {
                path: ppath.to_vec(),
                d: pid.map(|s| s.to_string()),
                key: (*key).to_string(),
                node: (*node).clone(),
                before_key,
            });
        }
    }
}

/// Positional reconciliation: pair the i-th old non-boundary sibling with the
/// i-th new one. Compatible pairs recurse (Replace on tag mismatch); a
/// comment-vs-noncomment pair is remove+insert; surplus old -> RemoveChild,
/// surplus new -> InsertChild. Used for fully-unkeyed lists; intentionally
/// positional (no moves) — matches the original's indexed-diff behavior.
fn reconcile_indexed(
    old_nb: &[(usize, &VNode)],
    new_nb: &[(usize, &VNode)],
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
            // Incompatible kind: remove old, insert new.
            push_remove_child(old_abs, old_node, ppath, pid, out);
            push_insert_child(new_abs, new_node, ppath, pid, out);
        }
    }
    // Surplus old -> remove (descending order so apply-index fallback is safe).
    for i in (common..old_nb.len()).rev() {
        let (old_abs, old_node) = old_nb[i];
        push_remove_child(old_abs, old_node, ppath, pid, out);
    }
    // Surplus new -> insert (ascending order).
    for &(new_abs, new_node) in new_nb.iter().skip(common) {
        push_insert_child(new_abs, new_node, ppath, pid, out);
    }
}

/// Keyed reconciliation with LIS-based move minimization.
///
/// - DUPLICATE KEYS (a key appearing >1 time on either side) are *ambiguous*:
///   keyed matching can't disambiguate them, so their siblings are reconciled
///   positionally instead (preventing a last-wins map from matching two new
///   nodes onto one old node and emitting a corrupting Replace).
/// - In the MIXED case (any effectively-unkeyed sibling interleaved with keyed
///   ones) the LIS-skip is disabled — every displaced keyed child gets a
///   MoveChild (#1260) — AND every effectively-unkeyed sibling that carries a
///   djust_id and changed absolute position also gets a MoveChild, so it is not
///   stranded by the keyed reorder.
/// - With `in_place` ([`siblings_left_in_place`]) that set decides what moves
///   instead: `{% if %}` blocks among the siblings were weighed with them.
#[allow(clippy::too_many_arguments)]
fn reconcile_keyed(
    old_nb: &[(usize, &VNode)],
    new_nb: &[(usize, &VNode)],
    keys: &SiblingKeys<'_>,
    in_place: Option<&AHashSet<usize>>,
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
    kids: Option<ChildContext>,
) {
    warn_duplicate_keys(old_nb, new_nb);

    // DJE-050: a raw unkeyed sibling alongside keyed ones. A whitespace-only
    // text node doesn't count: it is the " " the parser keeps between inline
    // items (#2999, `{% for %}<b dj-key=…>…</b> {% endfor %}`), not a
    // developer mistake, and warning on it would fire on every such list.
    let is_separator = |n: &VNode| {
        n.is_text()
            && n.text
                .as_deref()
                .is_some_and(djust_base::html_whitespace::is_html_whitespace_only)
    };
    // Keys derived from `id` by the opt-in `key_by_id` (#4228) do not count:
    // with that opt-in most parents mix id-keyed and id-less children (a
    // `<label>` beside an `<input id>`), which is expected, not a mistake.
    if new_nb
        .iter()
        .any(|(_, n)| n.key.is_none() && !is_separator(n))
        && new_nb
            .iter()
            .any(|(_, n)| n.key.is_some() && !crate::has_id_derived_key(n))
    {
        vdom_trace!("DJE-050: Mixed keyed/unkeyed siblings during keyed diff");
        tracing::warn!(
            "DJE-050: Mixed keyed/unkeyed siblings detected during keyed diff; \
             reconciliation may be suboptimal"
        );
    }

    // The LIS-skip is only sound for fully-(effectively-)keyed lists.
    let has_unkeyed = keys.old.iter().chain(&keys.new).any(Option::is_none);

    // Matched effective-keyed pairs, in NEW order: (old_list_pos, new_list_pos).
    let matched = keys.matched();

    // 1) Remove old effective-keyed children absent from new.
    for (pos, &(old_abs, old_node)) in old_nb.iter().enumerate() {
        if keys.old[pos].is_some_and(|k| !keys.new_at.contains_key(&k)) {
            push_remove_child(old_abs, old_node, ppath, pid, out);
        }
    }

    // 2) Positional group = effectively-unkeyed siblings (key None OR ambiguous).
    //    Move a repositioned member that carries a djust_id (#1260 generalization).
    let old_pos: Vec<(usize, &VNode)> = old_nb
        .iter()
        .zip(&keys.old)
        .filter(|(_, key)| key.is_none())
        .map(|(sibling, _)| *sibling)
        .collect();
    let new_pos: Vec<(usize, &VNode)> = new_nb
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
        if displaced && old_node.djust_id.is_none() {
            // #2999: an id-less sibling (a text such as the " " kept between
            // inline items, or ", ") that changes position can't be moved —
            // MoveChild addresses by dj-id — and left in place it would sit
            // at its OLD position among children that are being reordered
            // around it. Children that neither move nor get re-inserted must
            // already be in final relative order for the placement model
            // (patch.rs::apply_patches / the client's _applyPatchBatch)
            // to be exact, so re-create it at its new position instead.
            push_remove_child(old_abs, old_node, ppath, pid, out);
            push_insert_child(new_abs, new_node, ppath, pid, out);
        } else if positionally_compatible(old_node, new_node) {
            if displaced {
                out.push(Patch::MoveChild {
                    path: ppath.to_vec(),
                    d: pid.map(|s| s.to_string()),
                    from: old_abs,
                    to: new_abs,
                    child_d: Option::map(old_node.djust_id.clone(), String::from),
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
    //    `matched` is in NEW order; the sequence of old_list_pos is what we LIS.
    let keep: AHashSet<usize> = if let Some(in_place) = in_place {
        matched
            .iter()
            .map(|&(_, np)| np)
            .filter(|&np| in_place.contains(&new_nb[np].0))
            .collect()
    } else if has_unkeyed {
        // Mixed case: do NOT trust LIS; keep a pair "in place" only when its
        // absolute index is unchanged.
        let mut s = AHashSet::new();
        for &(op, np) in &matched {
            if old_nb[op].0 == new_nb[np].0 {
                s.insert(np);
            }
        }
        s
    } else {
        // Fully-keyed: keep the longest increasing subsequence of old positions.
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
            child_d: Option::map(old_node.djust_id.clone(), String::from),
        });
    }
}

/// Warns DJE-051 once per key appearing more than once on either side (the key
/// value is interpolated so the message names the offender). Such keys are
/// ambiguous: see [`SiblingKeys::of`].
fn warn_duplicate_keys(old_nb: &[(usize, &VNode)], new_nb: &[(usize, &VNode)]) {
    let mut ambiguous: AHashSet<&str> = AHashSet::new();
    for (which, list) in [("old", old_nb), ("new", new_nb)] {
        let mut seen: AHashSet<&str> = AHashSet::new();
        for (_, n) in list.iter() {
            if let Some(k) = n.key.as_deref() {
                if !seen.insert(k) && ambiguous.insert(k) {
                    vdom_trace!("DJE-051: Duplicate dj-key in {} children: {}", which, k);
                    tracing::warn!(
                        "DJE-051: Duplicate dj-key '{}' in {} children (each keyed sibling \
                         must have a unique key; ambiguous keys fall back to positional diffing)",
                        k,
                        which
                    );
                }
            }
        }
    }
}

fn push_remove_child(
    old_abs: usize,
    old_node: &VNode,
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
) {
    out.push(Patch::RemoveChild {
        path: ppath.to_vec(),
        d: pid.map(|s| s.to_string()),
        index: old_abs,
        child_d: Option::map(old_node.djust_id.clone(), String::from),
    });
}

fn push_insert_child(
    new_abs: usize,
    new_node: &VNode,
    ppath: &[usize],
    pid: Option<&str>,
    out: &mut Vec<Patch>,
) {
    out.push(Patch::InsertChild {
        path: ppath.to_vec(),
        d: pid.map(|s| s.to_string()),
        index: new_abs,
        node: new_node.clone(),
        ref_d: None,
    });
}

// ============================================================================
// Public: sync_ids
// ============================================================================

/// Copy stable `djust_id`s (and the matching `dj-id` attribute) from `old` onto
/// the logically-corresponding nodes of `new`, in place. Mirrors the diff's
/// matching so that after a render `new` (the next render's `old`) carries the
/// same ids the client DOM holds (#1408). dj-if-boundary aware: unmatched
/// boundaries are skipped (fresh ids preserved), matched boundaries recurse.
///
/// A pair the diff replaces whole keeps the ids of the new node, which is what
/// the `Replace` carried.
pub fn sync_ids(old: &VNode, new: &mut VNode) {
    if old.tag != new.tag || is_other_ignored_element(old, new) {
        return;
    }
    // Carry this node's id forward.
    if old.djust_id.is_some() {
        new.djust_id = old.djust_id.clone();
        if new.attrs.contains_key("dj-id") || old.attrs.contains_key("dj-id") {
            if let Some(id) = &old.djust_id {
                new.attrs
                    .insert("dj-id".to_string(), String::from(id.clone()));
            }
        }
    }
    sync_children(&old.children, &mut new.children);
}

fn sync_children(old: &[VNode], new: &mut [VNode]) {
    for (oi, ni) in pair_children(old, new) {
        sync_ids(&old[oi], &mut new[ni]);
    }
}

/// The children of `new` that continue a child of `old`, as `(old, new)`
/// indices: the pairing [`diff_children`] diffs by. The bodies of `{% if %}`
/// blocks present in both are paired with each other; the content of any other
/// block, and its markers, pair with nothing.
fn pair_children(old: &[VNode], new: &[VNode]) -> Pairs {
    fn pair(old: &[VNode], new: &[VNode], old_off: usize, new_off: usize, out: &mut Pairs) {
        let (old_boundaries, old_excluded) = find_top_level_boundaries(old);
        let (new_boundaries, new_excluded) = find_top_level_boundaries(new);
        if !old_boundaries.is_empty() && !new_boundaries.is_empty() {
            let old_ids: AHashMap<&str, &Boundary> =
                old_boundaries.iter().map(|b| (b.id.as_str(), b)).collect();
            for nb in &new_boundaries {
                if let Some(ob) = old_ids.get(nb.id.as_str()) {
                    pair(
                        &old[ob.open + 1..ob.close],
                        &new[nb.open + 1..nb.close],
                        old_off + ob.open + 1,
                        new_off + nb.open + 1,
                        out,
                    );
                }
            }
        }

        fn siblings<'a>(
            nodes: &'a [VNode],
            excluded: &[bool],
            offset: usize,
        ) -> Vec<(usize, &'a VNode)> {
            nodes
                .iter()
                .enumerate()
                .filter(|(i, _)| !excluded[*i])
                .map(|(i, n)| (offset + i, n))
                .collect()
        }
        let old_nb = siblings(old, &old_excluded, old_off);
        let new_nb = siblings(new, &new_excluded, new_off);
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
