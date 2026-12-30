//! Static/dynamic template splitting and shared static fragment caching (#4527).
//!
//! Analyzes a compiled template's effective AST once into immutable static
//! chunks (`Arc<str>`, shared process-wide across every connected view of that
//! template) and dynamic slot indices. Connected views store
//! [`CachedFragment::Static`] (`Arc<str>`, 0 owned bytes per socket) for
//! constant template segments and [`CachedFragment::Dynamic`] only for dynamic
//! slots.

use crate::inheritance::TemplateLoader;
use crate::parser::{Node, WrapperChildDeps};
use crate::renderer::{self, ChildCacheInput, ChildFragmentCache, ChildFragments, PartialRender};
use ahash::AHashSet;
use djust_core::{Context, Result};
use std::collections::HashSet;
use std::ops::Deref;
use std::sync::Arc;

/// A cached per-node rendered fragment (#4527).
///
/// Immutable static template nodes hold an `Arc<str>` pointing into the
/// template's process-wide [`StaticTemplateSplit`], costing 0 owned bytes per
/// connected socket. Dynamic slots hold their per-connection rendered `String`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CachedFragment {
    Static(Arc<str>),
    Dynamic(String),
}

impl CachedFragment {
    #[inline]
    pub fn as_str(&self) -> &str {
        match self {
            Self::Static(s) => s,
            Self::Dynamic(s) => s,
        }
    }

    /// Heap bytes owned exclusively by THIS socket (0 for `Static`).
    #[inline]
    pub fn owned_bytes(&self) -> usize {
        match self {
            Self::Static(_) => 0,
            Self::Dynamic(s) => s.capacity(),
        }
    }

    #[inline]
    pub fn is_static(&self) -> bool {
        matches!(self, Self::Static(_))
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.as_str().is_empty()
    }

    #[inline]
    pub fn len(&self) -> usize {
        self.as_str().len()
    }
}

impl Deref for CachedFragment {
    type Target = str;

    #[inline]
    fn deref(&self) -> &str {
        self.as_str()
    }
}

impl AsRef<str> for CachedFragment {
    #[inline]
    fn as_ref(&self) -> &str {
        self.as_str()
    }
}

/// Output of split-aware collecting / partial rendering (#4527).
#[derive(Debug, Default)]
pub struct PartialRenderSplit {
    pub html: String,
    /// One cached fragment per top-level node; they concatenate to `html`.
    /// Static nodes are `CachedFragment::Static(Arc<str>)` (0 owned bytes).
    pub fragments: Vec<CachedFragment>,
    /// Per-child cache for top-level wrappers (#4315).
    pub children: ChildFragmentCache,
    /// Indices of top-level nodes that were re-rendered.
    pub changed: Vec<usize>,
}

/// Immutable static/dynamic partition of a compiled template's effective AST (#4527).
///
/// Derived solely from the template AST before any user `Context` exists and
/// shared via `Arc<StaticTemplateSplit>` across all sockets of that template.
#[derive(Debug, Clone)]
pub struct StaticTemplateSplit {
    /// Per effective top-level node: `Some(Arc<str>)` for strictly static
    /// constant output, `None` for dynamic slots.
    pub static_fragments: Vec<Option<Arc<str>>>,
    /// Indices of dynamic top-level slots.
    pub dynamic_slots: Vec<usize>,
    /// Total bytes of immutable static top-level HTML shared across sockets.
    pub static_bytes: usize,
    /// Deduplicated non-empty static HTML chunks across the whole template AST
    /// (used to seed `djust_vdom::StaticVdomTable` with static strings and
    /// static element subtrees).
    pub static_chunks: Vec<Arc<str>>,
}

impl StaticTemplateSplit {
    /// Analyze `nodes` into immutable static chunks and dynamic slot indices.
    pub fn analyze(nodes: &[Node]) -> Arc<Self> {
        let mut static_fragments = Vec::with_capacity(nodes.len());
        let mut dynamic_slots = Vec::new();
        let mut static_bytes = 0usize;
        let mut seen_chunks: AHashSet<String> = AHashSet::new();
        let mut static_chunks: Vec<Arc<str>> = Vec::new();

        for (i, node) in nodes.iter().enumerate() {
            if let Some(html) = static_node_html(node) {
                static_bytes += html.len();
                let arc: Arc<str> = Arc::from(html);
                if !arc.is_empty() && seen_chunks.insert(arc.to_string()) {
                    static_chunks.push(arc.clone());
                }
                static_fragments.push(Some(arc));
            } else {
                dynamic_slots.push(i);
                static_fragments.push(None);
                // Harvest static literal chunks nested inside dynamic wrappers
                // (e.g. static markup inside `{% if %}` or `{% for %}` tags) so
                // `StaticVdomTable` shares those strings/subtrees too.
                collect_nested_static_chunks(node, &mut seen_chunks, &mut static_chunks);
            }
        }

        static_fragments.shrink_to_fit();
        dynamic_slots.shrink_to_fit();
        static_chunks.shrink_to_fit();

        Arc::new(Self {
            static_fragments,
            dynamic_slots,
            static_bytes,
            static_chunks,
        })
    }

    /// Borrow all static chunks as `&str` slices (for `StaticVdomTable::from_static_chunks`).
    pub fn chunk_slices(&self) -> Vec<&str> {
        self.static_chunks.iter().map(|s| s.as_ref()).collect()
    }
}

/// Render every top-level node using `split` so static top-level nodes reuse
/// their shared `Arc<str>` with zero allocation and zero per-socket copy.
pub fn render_nodes_collecting_split<L: TemplateLoader>(
    nodes: &[Node],
    child_deps: &[Option<WrapperChildDeps>],
    split: &StaticTemplateSplit,
    context: &Context,
    loader: Option<&L>,
) -> Result<PartialRenderSplit> {
    let mut context = context.clone();
    let mut rendered = PartialRenderSplit {
        html: String::with_capacity(split.static_bytes),
        fragments: Vec::with_capacity(nodes.len()),
        children: Vec::with_capacity(nodes.len()),
        changed: Vec::new(),
    };
    for (i, node) in nodes.iter().enumerate() {
        if let Some(Some(static_arc)) = split.static_fragments.get(i) {
            let mark = crate::model_bindings::begin_node();
            crate::model_bindings::record_text(static_arc);
            crate::model_bindings::end_node(mark);
            rendered.html.push_str(static_arc);
            rendered
                .fragments
                .push(CachedFragment::Static(static_arc.clone()));
            rendered.children.push(None);
            continue;
        }
        let mut children: Option<ChildFragments> = None;
        let deps = child_deps.get(i).and_then(Option::as_ref);
        let mark = crate::model_bindings::begin_node();
        let mut fragment = renderer::render_one_collecting_node::<L>(
            node,
            deps,
            &mut context,
            loader,
            &mut children,
        )?;
        crate::model_bindings::end_node(mark);
        rendered.html.push_str(&fragment);
        rendered
            .children
            .push(children.map(|c| c.fingerprinted_pub(&fragment)));
        if fragment.capacity() > fragment.len() + (fragment.len() >> 2) {
            fragment.shrink_to_fit();
        }
        rendered.fragments.push(CachedFragment::Dynamic(fragment));
    }
    if rendered.children.iter().all(Option::is_none) {
        rendered.children = Vec::new();
    }
    Ok(rendered)
}

/// Partial render using `split` and `CachedFragment` cache: static nodes always
/// resolve directly from `split` in O(1) without cloning any `String`.
#[allow(clippy::too_many_arguments)]
pub fn render_nodes_partial_split<L: TemplateLoader>(
    nodes: &[Node],
    node_deps: &[HashSet<String>],
    split: &StaticTemplateSplit,
    context: &Context,
    loader: Option<&L>,
    changed_keys: &HashSet<String>,
    node_html_cache: &[CachedFragment],
    children: ChildCacheInput<'_>,
) -> Result<PartialRenderSplit> {
    let mut context = context.clone();
    let mut rendered = PartialRenderSplit {
        html: String::with_capacity(split.static_bytes),
        fragments: Vec::with_capacity(nodes.len()),
        children: Vec::with_capacity(nodes.len()),
        changed: Vec::new(),
    };
    let mut context_may_have_changed = false;
    for (i, node) in nodes.iter().enumerate() {
        let latch_before = context_may_have_changed;
        if let Some(Some(static_arc)) = split.static_fragments.get(i) {
            if i < node_html_cache.len() {
                crate::model_bindings::reuse_node(i);
            } else {
                let mark = crate::model_bindings::begin_node();
                crate::model_bindings::record_text(static_arc);
                crate::model_bindings::end_node(mark);
            }
            rendered.html.push_str(static_arc);
            rendered
                .fragments
                .push(CachedFragment::Static(static_arc.clone()));
            rendered.children.push(None);
            continue;
        }
        context_may_have_changed |= node_deps
            .get(i)
            .is_none_or(|deps| deps.contains("*") && renderer::node_may_bind_names_pub(node));
        let needs_render = node_deps.get(i).is_none_or(|deps| {
            (context_may_have_changed && !deps.is_empty())
                || deps.contains("*")
                || i >= node_html_cache.len()
                || deps.iter().any(|dep| changed_keys.contains(dep))
        });
        let previous = children
            .fragments
            .get(i)
            .and_then(Option::as_ref)
            .filter(|entry| {
                node_html_cache
                    .get(i)
                    .is_some_and(|parent| entry.belongs_to(parent.as_str()))
            });
        let (frag, child_entry) = if !needs_render {
            crate::model_bindings::reuse_node(i);
            (node_html_cache[i].clone(), previous.cloned())
        } else {
            rendered.changed.push(i);
            let mark = crate::model_bindings::begin_node();
            let (mut html, entry) = renderer::render_one_partial_node::<L>(
                node,
                children.deps.get(i).and_then(Option::as_ref),
                changed_keys,
                previous,
                latch_before,
                &mut context,
                loader,
            )?;
            crate::model_bindings::end_node(mark);
            if html.capacity() > html.len() + (html.len() >> 2) {
                html.shrink_to_fit();
            }
            (CachedFragment::Dynamic(html), entry)
        };
        rendered.html.push_str(frag.as_str());
        rendered.fragments.push(frag);
        rendered.children.push(child_entry);
    }
    if rendered.children.iter().all(Option::is_none) {
        rendered.children = Vec::new();
    }
    Ok(rendered)
}

/// Convert a legacy `PartialRender` into `PartialRenderSplit` (used for the
/// rare unresolved-`extends` fallback path).
pub fn from_legacy_partial_render(rendered: PartialRender) -> PartialRenderSplit {
    PartialRenderSplit {
        html: rendered.html,
        fragments: rendered
            .fragments
            .into_iter()
            .map(CachedFragment::Dynamic)
            .collect(),
        children: rendered.children,
        changed: rendered.changed,
    }
}

/// Return the constant HTML string of `node` if and only if it has zero
/// dynamic dependencies, zero context mutations, and zero runtime side effects.
fn static_node_html(node: &Node) -> Option<String> {
    match node {
        Node::Text(s) => Some(s.clone()),
        Node::Comment => Some(String::new()),
        Node::TemplateTag(name) => template_tag_literal(name).map(String::from),
        Node::Located { nodes, .. } | Node::AutoEscape { nodes, .. } => {
            let mut out = String::new();
            for child in nodes {
                out.push_str(&static_node_html(child)?);
            }
            Some(out)
        }
        Node::Spaceless { nodes } => {
            let mut out = String::new();
            for child in nodes {
                out.push_str(&static_node_html(child)?);
            }
            Some(collapse_between_tags(&out))
        }
        // `{% filter %}` may invoke custom/locale/timezone-sensitive filters,
        // so keep it dynamic rather than folding at parse time.
        Node::Filter { .. } => None,
        _ => None,
    }
}

fn template_tag_literal(name: &str) -> Option<&'static str> {
    match name {
        "openblock" => Some("{%"),
        "closeblock" => Some("%}"),
        "openvariable" => Some("{{"),
        "closevariable" => Some("}}"),
        "openbrace" => Some("{"),
        "closebrace" => Some("}"),
        "opencomment" => Some("{#"),
        "closecomment" => Some("#}"),
        _ => None,
    }
}

/// Collapse whitespace strictly between HTML tags (`>   <` -> `><`), matching
/// Django's `{% spaceless %}` tag for constant static text.
fn collapse_between_tags(html: &str) -> String {
    let bytes = html.as_bytes();
    let mut out = String::with_capacity(html.len());
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] == b'>' {
            out.push('>');
            i += 1;
            let ws_start = i;
            while i < bytes.len() && bytes[i].is_ascii_whitespace() {
                i += 1;
            }
            if i < bytes.len() && bytes[i] == b'<' {
                // Drop whitespace strictly between `>` and `<`.
                continue;
            }
            out.push_str(&html[ws_start..i]);
        } else {
            let start = i;
            i += 1;
            while i < bytes.len() && bytes[i] != b'>' {
                i += 1;
            }
            out.push_str(&html[start..i]);
        }
    }
    out
}

/// Harvest static `Node::Text` fragments nested inside dynamic wrappers so
/// `djust_vdom::StaticVdomTable` can also share repeated static markup inside
/// `{% if %}` / `{% for %}` / `{% with %}` / `{% block %}` bodies.
fn collect_nested_static_chunks(node: &Node, seen: &mut AHashSet<String>, out: &mut Vec<Arc<str>>) {
    match node {
        Node::Text(s) => {
            if !s.is_empty() && seen.insert(s.clone()) {
                out.push(Arc::from(s.as_str()));
            }
        }
        Node::Located { nodes, .. }
        | Node::AutoEscape { nodes, .. }
        | Node::Spaceless { nodes }
        | Node::Filter { nodes, .. }
        | Node::Block { nodes, .. }
        | Node::With { nodes, .. }
        | Node::PartialDef {
            children: nodes, ..
        } => {
            for child in nodes {
                collect_nested_static_chunks(child, seen, out);
            }
        }
        Node::If {
            true_nodes,
            false_nodes,
            ..
        } => {
            for child in true_nodes {
                collect_nested_static_chunks(child, seen, out);
            }
            for child in false_nodes {
                collect_nested_static_chunks(child, seen, out);
            }
        }
        Node::For {
            nodes, empty_nodes, ..
        } => {
            for child in nodes {
                collect_nested_static_chunks(child, seen, out);
            }
            for child in empty_nodes {
                collect_nested_static_chunks(child, seen, out);
            }
        }
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Template;

    #[test]
    fn static_template_split_separates_static_chunks_and_dynamic_slots() {
        let tpl = Template::new(
            "<div dj-root><p>Count: {{ count }}</p><section class=\"card\">Static body</section><i>{{ label }}</i></div>",
        )
        .expect("parse");
        let split = tpl.static_split();
        assert_eq!(split.dynamic_slots.len(), 2);
        assert!(split.static_bytes > 50);
        assert!(
            split
                .static_fragments
                .iter()
                .filter(|f| f.is_some())
                .count()
                >= 3
        );
        assert!(!split.static_chunks.is_empty());
    }

    #[test]
    fn split_render_matches_legacy_collecting_and_partial_byte_for_byte() {
        let tpl = Template::new(
            "<div dj-root><p>Count: {{ count }}</p><section>Static markup</section><i>{{ label }}</i></div>",
        )
        .expect("parse");
        let mut ctx = Context::new();
        ctx.set("count".to_string(), djust_core::Value::Integer(1));
        ctx.set(
            "label".to_string(),
            djust_core::Value::String("a".to_string()),
        );

        let legacy = tpl
            .render_with_loader_collecting_children(&ctx, &crate::NoOpTemplateLoader)
            .expect("legacy");
        let split = tpl
            .render_with_loader_collecting_split(&ctx, &crate::NoOpTemplateLoader)
            .expect("split");

        assert_eq!(split.html, legacy.html);
        assert_eq!(split.fragments.len(), legacy.fragments.len());
        for (sf, lf) in split.fragments.iter().zip(&legacy.fragments) {
            assert_eq!(sf.as_str(), lf.as_str());
        }
        // Static fragments cost 0 owned bytes per connection!
        let owned_total: usize = split
            .fragments
            .iter()
            .map(CachedFragment::owned_bytes)
            .sum();
        assert!(owned_total < 32, "owned_total={owned_total}");

        // Partial render after changing `count` only
        ctx.set("count".to_string(), djust_core::Value::Integer(2));
        let mut changed = HashSet::new();
        changed.insert("count".to_string());
        let legacy2 = tpl
            .render_with_loader_partial_children(
                &ctx,
                &crate::NoOpTemplateLoader,
                &changed,
                &legacy.fragments,
                &legacy.children,
            )
            .expect("legacy2");
        let split2 = tpl
            .render_with_loader_partial_split(
                &ctx,
                &crate::NoOpTemplateLoader,
                &changed,
                &split.fragments,
                &split.children,
            )
            .expect("split2");
        assert_eq!(split2.html, legacy2.html);
        assert_eq!(split2.changed, legacy2.changed);
        // Static Arc pointers are literally shared (ptr_eq) across renders!
        for (a, b) in split.fragments.iter().zip(&split2.fragments) {
            if let (CachedFragment::Static(pa), CachedFragment::Static(pb)) = (a, b) {
                assert!(Arc::ptr_eq(pa, pb));
            }
        }
    }
}
