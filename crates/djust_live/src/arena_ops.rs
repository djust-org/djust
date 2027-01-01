//! Flat arena helpers, shared static VDOM table cache, and compact flat
//! `TextNodeIndex` for `RustLiveViewBackend` (#4527).

use crate::{
    decode_text_entities, find_dj_root_content_range, is_html_whitespace_only, scan_html_text_runs,
    text_change_needs_parse, TextRegionEdit, TextRegionPlan, TextRun, MAX_TEXT_REGIONS,
};
use djust_templates::static_split::{CachedFragment, StaticTemplateSplit};
use djust_templates::Template;
use djust_vdom::{ArenaNodeRef, StaticVdomTable, VNode, VdomArena};
use once_cell::sync::Lazy;
use std::collections::{HashMap, HashSet};
use std::mem::size_of;
use std::sync::{Arc, Mutex, Weak};

// ============================================================================
// Process-wide cache of immutable `Arc<StaticVdomTable>` per template split
// ============================================================================

const STATIC_TABLE_SLACK: usize = 64;

struct StaticTableEntry {
    split: Weak<StaticTemplateSplit>,
    table: Arc<StaticVdomTable>,
}

#[derive(Default)]
struct StaticVdomCache {
    entries: HashMap<usize, StaticTableEntry>,
    prune_at: usize,
}

impl StaticVdomCache {
    fn get_or_build(&mut self, split: &Arc<StaticTemplateSplit>) -> Arc<StaticVdomTable> {
        let key = Arc::as_ptr(split) as usize;
        if let Some(entry) = self.entries.get(&key) {
            if entry
                .split
                .upgrade()
                .is_some_and(|held| Arc::ptr_eq(&held, split))
            {
                return entry.table.clone();
            }
        }
        if self.entries.len() >= self.prune_at.max(STATIC_TABLE_SLACK) {
            self.entries.retain(|_, e| e.split.strong_count() > 0);
            self.prune_at = (self.entries.len() * 2).max(STATIC_TABLE_SLACK);
        }
        let slices = split.chunk_slices();
        let table = StaticVdomTable::from_static_chunks(&slices);
        self.entries.insert(
            key,
            StaticTableEntry {
                split: Arc::downgrade(split),
                table: table.clone(),
            },
        );
        table
    }
}

static STATIC_VDOM_TABLES: Lazy<Mutex<StaticVdomCache>> =
    Lazy::new(|| Mutex::new(StaticVdomCache::default()));

/// Return the shared immutable [`StaticVdomTable`] for `template`, building it
/// once from its static AST chunks and sharing it across every connected view.
pub(crate) fn shared_static_vdom(template: &Template) -> Arc<StaticVdomTable> {
    let split = template.static_split();
    let mut cache = match STATIC_VDOM_TABLES.lock() {
        Ok(guard) => guard,
        Err(poisoned) => poisoned.into_inner(),
    };
    cache.get_or_build(&split)
}

/// Unpack a sleeping tree (`VdomArena::pack` binary format, with fallback to
/// legacy MessagePack `VNode` bytes).
pub(crate) fn unpack_arena(
    packed: &[u8],
    shared: Option<Arc<StaticVdomTable>>,
) -> Option<VdomArena> {
    if let Some(arena) = VdomArena::unpack(packed, shared.clone()) {
        return Some(arena);
    }
    let vnode: VNode = rmp_serde::from_slice(packed).ok()?;
    Some(VdomArena::from_vnode_shared(&vnode, shared))
}

// ============================================================================
// Compact flat TextNodeIndex (contiguous spans + contiguous path slab)
// ============================================================================

/// One entry in [`TextNodeIndex`]: 16 bytes, zero per-entry heap allocation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(C)]
pub(crate) struct TextNodeSpan {
    pub(crate) html_start: u32,
    pub(crate) html_end: u32,
    pub(crate) path_start: u32,
    pub(crate) path_len: u16,
    _pad: u16,
}

/// Contiguous flat index of every VDOM text node paired with its raw HTML byte
/// range, replacing `Vec<TextNodeEntry>` with per-entry `Box<[u32]>` (#4527).
#[derive(Clone, Debug, Default)]
pub(crate) struct TextNodeIndex {
    pub(crate) entries: Vec<TextNodeSpan>,
    pub(crate) paths: Vec<u32>,
}

impl TextNodeIndex {
    #[inline]
    pub(crate) fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    #[cfg(test)]
    #[inline]
    pub(crate) fn len(&self) -> usize {
        self.entries.len()
    }

    #[inline]
    pub(crate) fn path_of(&self, idx: usize) -> Vec<usize> {
        let e = self.entries[idx];
        let start = e.path_start as usize;
        let end = start + e.path_len as usize;
        self.paths[start..end].iter().map(|&p| p as usize).collect()
    }

    /// Deterministic owned heap bytes for `retained_bytes()`.
    pub(crate) fn retained_bytes(&self) -> usize {
        size_of::<Self>()
            + self.entries.capacity() * size_of::<TextNodeSpan>()
            + self.paths.capacity() * size_of::<u32>()
    }
}

// ============================================================================
// Arena-native text-node helpers and fast paths
// ============================================================================

pub(crate) fn is_accumulating_container_arena(
    node: ArenaNodeRef<'_>,
    ids: &HashSet<String>,
) -> bool {
    !ids.is_empty()
        && matches!(
            node.attr_borrowed("dj-update"),
            Some("append") | Some("prepend")
        )
        && node.attr_borrowed("id").is_some_and(|id| ids.contains(id))
}

/// Decode `raw` for the text node at `path` inside `arena` (#2898).
pub(crate) fn text_node_value_arena(
    arena: &VdomArena,
    path: &[usize],
    raw: &str,
) -> Option<String> {
    let (_, parent_path) = path.split_last()?;
    let parent = arena.node_at_path(parent_path)?;
    let ignored = |node: ArenaNodeRef<'_>| node.attr_borrowed("dj-update") == Some("ignore");
    if (0..=parent_path.len()).any(|n| arena.node_at_path(&parent_path[..n]).is_some_and(ignored)) {
        return None;
    }
    let raw_parent = djust_core::raw_text::is_raw_text_element(parent.tag());
    if raw_parent {
        let foreign = (0..=parent_path.len()).any(|n| {
            arena.node_at_path(&parent_path[..n]).is_some_and(|a| {
                a.tag().eq_ignore_ascii_case("svg") || a.tag().eq_ignore_ascii_case("math")
            })
        });
        return if foreign { None } else { Some(raw.to_string()) };
    }
    decode_text_entities(raw).map(std::borrow::Cow::into_owned)
}

fn runs_match_text_nodes_arena(
    runs: &[TextRun<'_>],
    nodes: &[(Vec<usize>, String, String)],
    arena: &VdomArena,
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
                    .and_then(|(_, parent_path)| arena.node_at_path(parent_path));
                match (parent, open) {
                    (Some(parent), Some(open)) => parent.tag().eq_ignore_ascii_case(open),
                    (Some(_), None) => path.len() == 1,
                    (None, _) => false,
                }
            })
}

/// Build the compact flat [`TextNodeIndex`] directly from `html` and `arena`.
pub(crate) fn build_text_node_index_arena(html: &str, arena: &VdomArena) -> TextNodeIndex {
    if html.len() > u32::MAX as usize {
        return TextNodeIndex::default();
    }
    let (scan_from, scan_to) = find_dj_root_content_range(html).unwrap_or((0, html.len()));
    let Some(runs) = scan_html_text_runs(&html[scan_from..scan_to]) else {
        return TextNodeIndex::default();
    };
    let mut vdom_nodes: Vec<(Vec<usize>, String, String)> = Vec::new();
    arena.collect_text_nodes(&mut vdom_nodes);

    if !runs_match_text_nodes_arena(&runs, &vdom_nodes, arena) {
        return TextNodeIndex::default();
    }

    let total_path_elems: usize = vdom_nodes.iter().map(|(p, _, _)| p.len()).sum();
    let mut entries = Vec::with_capacity(runs.len());
    let mut paths = Vec::with_capacity(total_path_elems);

    for ((s, e, _), (path, _text, _djust_id)) in runs.into_iter().zip(vdom_nodes) {
        let Ok(html_start) = u32::try_from(s + scan_from) else {
            return TextNodeIndex::default();
        };
        let Ok(html_end) = u32::try_from(e + scan_from) else {
            return TextNodeIndex::default();
        };
        let Ok(path_start) = u32::try_from(paths.len()) else {
            return TextNodeIndex::default();
        };
        let Ok(path_len) = u16::try_from(path.len()) else {
            return TextNodeIndex::default();
        };
        for seg in path {
            let Ok(seg32) = u32::try_from(seg) else {
                return TextNodeIndex::default();
            };
            paths.push(seg32);
        }
        entries.push(TextNodeSpan {
            html_start,
            html_end,
            path_start,
            path_len,
            _pad: 0,
        });
    }

    entries.shrink_to_fit();
    paths.shrink_to_fit();
    TextNodeIndex { entries, paths }
}

/// Build the fragment-index -> `(path, djust_id)` map directly from `arena`.
pub(crate) fn build_fragment_text_map_arena(
    fragments: &[CachedFragment],
    arena: &VdomArena,
    full_html: &str,
) -> HashMap<usize, (Vec<usize>, String)> {
    let mut map = HashMap::new();
    let mut text_nodes: Vec<(Vec<usize>, String, String)> = Vec::new();
    arena.collect_text_nodes(&mut text_nodes);

    let mut frag_starts: Vec<usize> = Vec::with_capacity(fragments.len());
    let mut cursor = 0;
    for f in fragments {
        frag_starts.push(cursor);
        cursor += f.len();
    }

    let (root_start, root_end) =
        find_dj_root_content_range(full_html).unwrap_or((0, full_html.len()));
    let runs = match scan_html_text_runs(&full_html[root_start..root_end]) {
        Some(r) => r,
        None => return map,
    };
    if !runs_match_text_nodes_arena(&runs, &text_nodes, arena) {
        return map;
    }
    let runs: Vec<(usize, usize)> = runs
        .into_iter()
        .map(|(s, e, _)| (s + root_start, e + root_start))
        .collect();

    for (idx, frag) in fragments.iter().enumerate() {
        let s = frag.as_str();
        if s.contains('<') || s.is_empty() {
            continue;
        }
        let frag_start = frag_starts[idx];
        let frag_end = frag_start + s.len();
        for (i, &(rs, re)) in runs.iter().enumerate() {
            if rs <= frag_start && frag_end <= re {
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

/// Single-span text-region fast path directly over [`VdomArena`] + [`TextNodeIndex`].
pub(crate) fn try_text_region_fast_path_arena(
    old_html: &str,
    new_html: &str,
    old_arena: &VdomArena,
    index: &mut TextNodeIndex,
) -> Option<TextRegionPlan> {
    if index.is_empty() || new_html.len() > u32::MAX as usize {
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
    let mut sfx = 0;
    let max_sfx = min_len - pfx;
    while sfx < max_sfx && old_bytes[old_len - 1 - sfx] == new_bytes[new_len - 1 - sfx] {
        sfx += 1;
    }

    while pfx > 0 && !old_html.is_char_boundary(pfx) {
        pfx -= 1;
    }
    while pfx > 0 && !new_html.is_char_boundary(pfx) {
        pfx -= 1;
    }
    while sfx > 0
        && (!old_html.is_char_boundary(old_len - sfx) || !new_html.is_char_boundary(new_len - sfx))
    {
        sfx -= 1;
    }

    if pfx == old_len && pfx == new_len {
        return Some(TextRegionPlan::default());
    }
    if pfx > old_len - sfx || pfx > new_len - sfx {
        return None;
    }

    let old_mid = &old_html[pfx..old_len - sfx];
    let new_mid = &new_html[pfx..new_len - sfx];
    if old_mid.as_bytes().iter().any(|&b| b == b'<' || b == b'>')
        || new_mid.as_bytes().iter().any(|&b| b == b'<' || b == b'>')
    {
        return None;
    }

    let after_idx = old_len - sfx;
    if after_idx < old_len && old_bytes[after_idx] == b'>' {
        return None;
    }

    let pfx_u32 = u32::try_from(pfx).ok()?;
    let entry_idx = {
        use std::cmp::Ordering;
        match index.entries.binary_search_by(|e| {
            if pfx_u32 < e.html_start {
                Ordering::Greater
            } else if pfx_u32 >= e.html_end {
                Ordering::Less
            } else {
                Ordering::Equal
            }
        }) {
            Ok(i) => i,
            Err(_) => return None,
        }
    };
    let entry = index.entries[entry_idx];
    let entry_start = entry.html_start as usize;
    let old_html_end = entry.html_end as usize;
    let offset_in_text = pfx - entry_start;

    if pfx + old_mid.len() > old_html_end {
        return None;
    }

    let path = index.path_of(entry_idx);
    let (old_text, djust_id) = old_arena.text_node_at(&path)?;
    let (old_text, djust_id) = (old_text.to_string(), djust_id.into_owned());

    if old_html_end > old_len
        || !old_html.is_char_boundary(entry_start)
        || !old_html.is_char_boundary(old_html_end)
    {
        return None;
    }
    let old_raw = &old_html[entry_start..old_html_end];
    if text_node_value_arena(old_arena, &path, old_raw).as_deref() != Some(old_text.as_str()) {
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
    let new_text = text_node_value_arena(old_arena, &path, &new_raw)?;
    if is_html_whitespace_only(&new_text) {
        return None;
    }
    if !old_arena.all_mutable_text_nodes(std::slice::from_ref(&path)) {
        return None;
    }

    let new_html_end = u32::try_from(old_html_end + new_mid.len() - old_mid.len()).ok()?;
    index.entries[entry_idx].html_end = new_html_end;
    if new_mid.len() != old_mid.len() {
        let delta_add = new_mid.len() as isize - old_mid.len() as isize;
        for e in &mut index.entries[entry_idx + 1..] {
            e.html_start = (e.html_start as isize + delta_add) as u32;
            e.html_end = (e.html_end as isize + delta_add) as u32;
        }
    }

    let d = if djust_id.is_empty() {
        None
    } else {
        Some(djust_id)
    };
    let patch = old_arena.set_text_patch(path.clone(), d, new_text.clone());
    Some(TextRegionPlan {
        edits: vec![TextRegionEdit {
            path,
            text: new_text,
        }],
        patches: vec![patch],
    })
}

/// Multi-span text-region fast path directly over [`VdomArena`] + [`TextNodeIndex`].
pub(crate) fn try_multi_text_region_fast_path_arena(
    old_html: &str,
    new_html: &str,
    old_arena: &VdomArena,
    index: &mut TextNodeIndex,
) -> Option<TextRegionPlan> {
    if index.is_empty() || new_html.len() > u32::MAX as usize {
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

    let pfx_u32 = u32::try_from(pfx).ok()?;
    let mut i = index.entries.partition_point(|e| e.html_start <= pfx_u32);
    if i == 0 {
        return None;
    }
    i -= 1;
    if pfx > index.entries[i].html_end as usize {
        return None;
    }
    let first = i;

    let mut changes: Vec<(usize, usize, String)> = Vec::new();
    let mut shift: isize = 0;
    loop {
        let entry = index.entries[i];
        let e_start = entry.html_start as usize;
        let e_end = entry.html_end as usize;
        if old_bytes.get(e_end) != Some(&b'<') {
            return None;
        }
        let new_start = usize::try_from(e_start as isize + shift).ok()?;
        let new_end = new_start
            + new_bytes
                .get(new_start..)?
                .iter()
                .position(|&b| b == b'<')?;
        let old_raw = old_html.get(e_start..e_end)?;
        let new_raw = new_html.get(new_start..new_end)?;
        if old_raw != new_raw {
            if changes.len() == MAX_TEXT_REGIONS {
                return None;
            }
            if new_raw.bytes().any(|b| b == b'>') || text_change_needs_parse(old_raw, new_raw) {
                return None;
            }
            let entry_path = index.path_of(i);
            let (old_text, _) = old_arena.text_node_at(&entry_path)?;
            if text_node_value_arena(old_arena, &entry_path, old_raw).as_deref() != Some(old_text) {
                return None;
            }
            let new_text = text_node_value_arena(old_arena, &entry_path, new_raw)?;
            if is_html_whitespace_only(&new_text) {
                return None;
            }
            if !old_arena.all_mutable_text_nodes(std::slice::from_ref(&entry_path)) {
                return None;
            }
            changes.push((i, new_raw.len(), new_text));
            shift += new_raw.len() as isize - old_raw.len() as isize;
        }
        if e_end >= tail_start && shift == final_shift {
            break;
        }
        let Some(&next) = index.entries.get(i + 1) else {
            if old_bytes.get(e_end..)? != new_bytes.get(new_end..)? {
                return None;
            }
            break;
        };
        let next_start = next.html_start as usize;
        let next_new_start = usize::try_from(next_start as isize + shift).ok()?;
        if next_start < e_end
            || next_new_start < new_end
            || old_bytes.get(e_end..next_start)? != new_bytes.get(new_end..next_new_start)?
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
        let path = index.path_of(*idx);
        let (_, own_id) = old_arena.text_node_at(&path)?;
        let d = if own_id.is_empty() {
            None
        } else {
            Some(own_id.into_owned())
        };
        let patch = old_arena.set_text_patch(path.clone(), d, new_text.clone());
        patches.push(patch);
        edits.push(TextRegionEdit {
            path,
            text: new_text.clone(),
        });
    }

    let mut delta: isize = 0;
    let mut pending = changes.into_iter().peekable();
    for (j, entry) in index.entries.iter_mut().enumerate().skip(first) {
        let start = (entry.html_start as isize + delta) as usize;
        if let Some((_, new_run_len, _)) = pending.next_if(|c| c.0 == j) {
            let old_run_len = (entry.html_end - entry.html_start) as usize;
            entry.html_start = start as u32;
            entry.html_end = (start + new_run_len) as u32;
            delta += new_run_len as isize - old_run_len as isize;
        } else {
            let old_start = entry.html_start as isize;
            entry.html_end = (entry.html_end as isize + (start as isize - old_start)) as u32;
            entry.html_start = start as u32;
        }
    }
    Some(TextRegionPlan { edits, patches })
}

/// Apply [`TextRegionEdit`]s directly to a [`VdomArena`] in place.
pub(crate) fn apply_text_region_edits_arena(
    arena: &mut VdomArena,
    edits: &[TextRegionEdit],
) -> bool {
    let paths: Vec<Vec<usize>> = edits.iter().map(|e| e.path.clone()).collect();
    if !arena.all_mutable_text_nodes(&paths) {
        return false;
    }
    for edit in edits {
        if !arena.set_text_at_path(&edit.path, &edit.text) {
            return false;
        }
    }
    true
}
