//! Regression tests for issue #1252: `splice_ignore_subtrees` must clear
//! `cached_html` on the spliced node so a stale serialization does not
//! survive a conditional re-render that wraps an ignored subtree.
//!
//! The bug: after `splice_ignore_subtrees`, the new tree carried over the
//! OLD `cached_html`. If the surrounding markup changed (e.g., a wrapping
//! conditional toggled), `to_html()` returned the cached old HTML — even
//! though the ignored subtree's *contents* had themselves been edited
//! upstream and never re-cached.
//!
//! Fix: after splicing children/IDs, set `new.cached_html = None` so
//! `cache_ignore_subtree_html` (or `to_html()` itself) recomputes on the
//! next render.

use djust_vdom::diff::sync_ids;
use djust_vdom::patch::apply_patches;
use djust_vdom::{
    cache_ignore_subtree_html, diff, ensure_id_counter_at_least, max_djust_id_in, parse_html,
    parse_html_continue, splice_ignore_subtrees, Patch, VNode,
};

/// After `splice_ignore_subtrees`, the new node's `cached_html` must be
/// `None` (not copied from old). This is the load-bearing assertion: the
/// audit's documented failure mode is "stale cache survives".
#[test]
fn test_splice_clears_cached_html_on_ignored_node() {
    // Build the OLD tree with an ignored subtree that has been cached.
    let old_html = r#"<div><div dj-update="ignore"><span>old</span></div></div>"#;
    let mut old = parse_html(old_html).unwrap();
    cache_ignore_subtree_html(&mut old);

    // Sanity-check: the old tree's ignored child has a cached HTML string.
    let old_ignored = &old.children[0];
    assert_eq!(
        old_ignored.attrs.get("dj-update").map(String::as_str),
        Some("ignore")
    );
    assert!(
        old_ignored.cached_html.is_some(),
        "precondition: cache_ignore_subtree_html should have populated cached_html"
    );

    // Build a NEW tree (same shape) — fresh parse, no cache yet.
    let new_html = r#"<div><div dj-update="ignore"><span>doesn't matter</span></div></div>"#;
    let mut new = parse_html(new_html).unwrap();
    assert!(
        new.children[0].cached_html.is_none(),
        "precondition: freshly-parsed tree has no cache"
    );

    // Splice. The new node's children + djust_id should come from old,
    // BUT cached_html must be cleared so it gets recomputed.
    splice_ignore_subtrees(&old, &mut new);

    let new_ignored = &new.children[0];
    assert_eq!(
        new_ignored.attrs.get("dj-update").map(String::as_str),
        Some("ignore")
    );
    assert_eq!(
        new_ignored.cached_html, None,
        "REGRESSION #1252: splice_ignore_subtrees must clear cached_html, \
         not copy stale cache from old. Otherwise to_html() returns the \
         OLD serialization even after the surrounding markup changes."
    );
}

/// End-to-end scenario: the cache invalidation matters when `to_html()`
/// runs on a tree where the OLD ignored subtree had a stale cache that
/// no longer reflects current content.
#[test]
fn test_splice_recomputes_html_after_invalidation() {
    // Build OLD tree. Cache it. Then mutate the cached node's text via the
    // cached HTML directly (simulating a stale cache).
    let old_html = r#"<div><div dj-update="ignore"><span>STALE</span></div></div>"#;
    let mut old = parse_html(old_html).unwrap();
    cache_ignore_subtree_html(&mut old);

    // Forge a stale cache: pretend the cache holds out-of-date content.
    // (This simulates the bug surface — the cache no longer matches the
    // children, but splicing copies it forward anyway.)
    old.children[0].cached_html = Some(Box::<str>::from(
        r#"<div dj-update="ignore"><span>VERY-STALE-CACHE</span></div>"#.to_string(),
    ));

    // Splice into a fresh tree.
    let new_html = r#"<div><div dj-update="ignore"><span>STALE</span></div></div>"#;
    let mut new = parse_html(new_html).unwrap();
    splice_ignore_subtrees(&old, &mut new);

    // After the fix: cached_html on the spliced node is None, so to_html()
    // serializes the actual children — which match `old.children` (preserved
    // by splice for ignore semantics) and DO NOT contain the stale string.
    let rendered = new.to_html();
    assert!(
        !rendered.contains("VERY-STALE-CACHE"),
        "REGRESSION #1252: stale cache leaked into render output. Got: {}",
        rendered
    );
}

/// Building block: when there is no `dj-update="ignore"`, behavior is
/// unchanged — recursion descends and no cache is touched.
#[test]
fn test_splice_no_ignore_does_not_touch_cache() {
    let old_html = r#"<div><span>hello</span></div>"#;
    let mut old = parse_html(old_html).unwrap();
    // Synthetic cache on a non-ignored node — should NOT be cleared by splice
    // since splice only touches the matched ignore-marked node.
    old.cached_html = Some(Box::<str>::from("synthetic".to_string()));

    let new_html = r#"<div><span>hello</span></div>"#;
    let mut new = parse_html(new_html).unwrap();

    splice_ignore_subtrees(&old, &mut new);
    // The new root has no dj-update attr, so cache stays None.
    assert!(new.cached_html.is_none());
}

/// Helper: construct a small VDOM with an ignored subtree using the
/// builder API so the test does not depend on parser quirks.
#[test]
fn test_splice_clears_cached_html_via_builder() {
    let mut old = VNode::element("div").with_child(
        VNode::element("section")
            .with_attr("dj-update", "ignore")
            .with_child(VNode::text("inner")),
    );
    // Force a cached_html on the ignored node, simulating prior render.
    old.children[0].cached_html = Some(Box::<str>::from("CACHED-OLD".to_string()));

    let mut new = VNode::element("div").with_child(
        VNode::element("section")
            .with_attr("dj-update", "ignore")
            .with_child(VNode::text("inner-new")),
    );
    assert!(new.children[0].cached_html.is_none());

    splice_ignore_subtrees(&old, &mut new);

    assert_eq!(
        new.children[0].cached_html, None,
        "REGRESSION #1252: cached_html must be None after splice"
    );
}

// ---------------------------------------------------------------------------
// Which element keeps its content: the SAME ignored element, found the way the
// diff pairs elements. It was the element with the same tag at the same index.
// ---------------------------------------------------------------------------

/// The server's tree, and a client tree that only ever gets the patches.
struct Page {
    server: VNode,
    client: VNode,
}

impl Page {
    fn new(html: &str) -> Self {
        let mut server = parse_html(html).unwrap();
        cache_ignore_subtree_html(&mut server);
        Page {
            client: server.clone(),
            server,
        }
    }

    /// One render, in the order the server's diff path runs the steps.
    fn render(&mut self, html: &str) -> Vec<Patch> {
        ensure_id_counter_at_least(max_djust_id_in(&self.server).unwrap_or(0) + 1);
        let mut new = parse_html_continue(html).unwrap();
        splice_ignore_subtrees(&self.server, &mut new);
        let patches = diff(&self.server, &new);
        apply_patches(&mut self.client, &patches);
        sync_ids(&self.server, &mut new);
        cache_ignore_subtree_html(&mut new);
        self.server = new;
        assert_eq!(outline(&self.client), outline(&self.server), "{patches:?}");
        patches
    }

    fn shows(&self, want: &str) {
        assert_eq!(outline(&self.client), outline(&parse_html(want).unwrap()));
    }
}

/// Tags, attributes and text, without the ids. `dj-key` is left out too: the
/// diff never removes a `dj-*` attribute from the page.
fn outline(node: &VNode) -> String {
    if node.is_text() || node.is_comment() {
        return format!("{}'{}'", node.tag, node.text.as_deref().unwrap_or(""));
    }
    let attrs: Vec<_> = node
        .attrs
        .iter()
        .filter(|(k, _)| *k != "dj-id" && *k != "dj-key")
        .collect();
    let children: String = node.children.iter().map(outline).collect();
    format!("<{} {attrs:?}>{children}</>", node.tag)
}

fn root(inner: &str) -> String {
    format!("<div dj-root>{inner}</div>")
}

fn card(attrs: &str, text: &str) -> String {
    format!("<div {attrs} dj-update=\"ignore\"><p>{text}</p></div>")
}

#[test]
fn a_new_keyed_ignored_element_shows_its_own_content() {
    let cards = |ids: &[u32]| {
        root(
            &ids.iter()
                .map(|id| card(&format!("dj-key=\"{id}\""), &format!("w{id}")))
                .collect::<String>(),
        )
    };
    let mut page = Page::new(&cards(&[1, 2]));
    page.render(&cards(&[3, 1, 2]));
    page.shows(&cards(&[3, 1, 2]));
    page.render(&cards(&[2]));
    page.shows(&cards(&[2]));
}

#[test]
fn an_element_ignored_for_the_first_time_gets_the_content_just_rendered() {
    let page_with = |body: &str| root(&format!("<!--dj-if id=\"if-0\"-->{body}<!--/dj-if-->"));
    let chart = page_with(&card("", "CHART"));
    let mut page = Page::new(&page_with("<div>Loading</div>"));
    page.render(&chart);
    page.shows(&chart);
    // From then on the content is the client's.
    page.render(&page_with(&card("", "CHART 2")));
    page.shows(&chart);
}

#[test]
fn two_ignored_elements_with_different_ids_do_not_share_content() {
    let tab = |id: &str, text: &str| {
        root(&format!(
            "<!--dj-if id=\"if-0\"-->{}<!--/dj-if-->",
            card(&format!("id=\"{id}\""), text)
        ))
    };
    let mut page = Page::new(&tab("c1", "one"));
    page.render(&tab("c2", "two"));
    page.shows(&tab("c2", "two"));
    page.render(&tab("c1", "one"));
    page.shows(&tab("c1", "one"));
}

#[test]
fn a_neighbour_that_comes_and_goes_leaves_an_ignored_element_alone() {
    for chart_attrs in ["id=\"chart\"", ""] {
        let with_errors = |errors: &[&str], chart: &str| {
            let errors: String = errors
                .iter()
                .map(|e| format!("<div class=\"err\">{e}</div>"))
                .collect();
            root(&(errors + &card(chart_attrs, chart)))
        };
        let mut page = Page::new(&with_errors(&[], "CHART"));
        // What a chart library drew: only this element has it.
        page.client.children[0].children[0].children[0].text = Some("DRAWN".into());
        let patches = page_patches(&mut page, &with_errors(&["x", "y"], "again"));
        assert!(
            patches
                .iter()
                .all(|p| matches!(p, Patch::InsertChild { .. })),
            "the errors are inserted and the chart is not touched: {patches:?}"
        );
        let patches = page_patches(&mut page, &with_errors(&[], "again"));
        assert!(
            patches
                .iter()
                .all(|p| matches!(p, Patch::RemoveChild { .. })),
            "the errors are removed and the chart is not touched: {patches:?}"
        );
        page.shows(&with_errors(&[], "DRAWN"));
    }
}

/// [`Page::render`] for a page the client changed: the server's tree does not
/// know about that, so the two are not compared.
fn page_patches(page: &mut Page, html: &str) -> Vec<Patch> {
    let mut client = page.client.clone();
    page.client = page.server.clone();
    let patches = page.render(html);
    apply_patches(&mut client, &patches);
    page.client = client;
    patches
}

#[test]
fn an_ignored_element_keeps_its_first_content_in_random_renders() {
    use std::collections::HashMap;
    let mut state = 0x2545_F491_4F6C_DD1D_u64;
    let mut below = |n: usize| {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        (state >> 11) as usize % n
    };
    for _ in 0..300 {
        // The content each ignored element should show, by its id.
        let mut shown: HashMap<usize, String> = HashMap::new();
        let mut page: Option<Page> = None;
        for turn in 0..5 {
            let mut ids: Vec<usize> = (0..4).collect();
            for i in (1..4).rev() {
                ids.swap(i, below(i + 1));
            }
            let (mut html, mut want) = (String::new(), String::new());
            let mut now = HashMap::new();
            let present = below(5);
            for (slot, id) in ids.iter().enumerate() {
                if slot < present {
                    let own = format!("c{id} turn {turn}");
                    let kept = shown.get(id).unwrap_or(&own).clone();
                    let attrs = [format!("id=\"c{id}\""), format!("dj-key=\"k{id}\"")];
                    html += &card(&attrs[id % 2], &own);
                    want += &card(&attrs[id % 2], &kept);
                    now.insert(*id, kept);
                }
                // The markers are always there: the reference model numbers the
                // nodes of an inserted block itself, unlike the browser.
                let other = match below(4) {
                    0 => format!("<div class=\"e\">{turn}</div>"),
                    1 => format!("<div dj-key=\"r{id}\">{turn}</div>"),
                    2 => format!("<!--dj-if id=\"if-{slot}\"--><div>b{turn}</div><!--/dj-if-->"),
                    _ => String::new(),
                };
                let other = if other.starts_with("<!--") {
                    other
                } else {
                    other + &format!("<!--dj-if id=\"if-{slot}\"--><!--/dj-if-->")
                };
                html += &other;
                want += &other;
            }
            shown = now;
            match &mut page {
                Some(page) => {
                    page.render(&root(&html));
                    page.shows(&root(&want));
                }
                None => page = Some(Page::new(&root(&html))),
            }
        }
    }
}
