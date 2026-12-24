//! #1970 — parsed-subtree loop cache: djust_vdom splice + dj-id re-walk tests.
//!
//! The load-bearing correctness primitive is `splice_loop_placeholders`: it
//! replaces `<dj-pc h=...>` placeholders with cached subtrees and re-assigns
//! ALL dj-ids by a pre-order re-walk so the assembled tree is byte-identical to
//! a fresh full parse. dj-ids are purely positional (the parser assigns them
//! pre-order), so a cached subtree carrying stale ids is position-WRONG when
//! reused; the re-walk is what makes the cache correct.
//!
//! Companion: the END-TO-END byte-identity battery (cache ON == OFF through the
//! real `RustLiveView.render_with_diff` path) lives in the Python suite
//! `python/djust/tests/test_loop_render_cache_1967.py`.

use djust_vdom::{
    ensure_id_counter_at_least, max_djust_id_in, parse_html, parse_html_continue, reset_id_counter,
    set_id_counter, splice_loop_placeholders, VNode,
};
use std::collections::HashMap;

/// Collect every element dj-id in pre-order (document) order.
fn collect_ids(node: &VNode, out: &mut Vec<String>) {
    if let Some(id) = &node.djust_id {
        out.push(String::from(id.clone()));
    }
    for c in &node.children {
        collect_ids(c, out);
    }
}

/// Cache an item's parsed subtree roots (ids irrelevant — the splice re-walks).
fn parse_item(html: &str) -> Vec<VNode> {
    reset_id_counter();
    let root = parse_html(&format!("<x>{html}</x>")).unwrap();
    root.children
}

/// A fixed per-render sentinel tag for these unit tests (nonce 0x7f).
/// Production composes this from a random nonce via
/// `djust_templates::loop_cache::placeholder_tag`; here we pin one value.
const SENTINEL: &str = "dj-pc-7f";

// ---------------------------------------------------------------------------
// Core: splice + re-walk reproduces a fresh full parse, byte-for-byte.
// ---------------------------------------------------------------------------

#[test]
fn splice_initial_reproduces_fresh_parse_ids() {
    let full = "<ul><li dj-key=\"1\"><span>a</span></li><li dj-key=\"2\"><span>b</span></li><li dj-key=\"3\"><span>c</span></li></ul>";
    reset_id_counter();
    let control = parse_html(full).unwrap();
    let mut control_ids = Vec::new();
    collect_ids(&control, &mut control_ids);

    // Three cached item subtrees (all parse-cache HITs → all placeholders).
    let mut subtrees: HashMap<u64, Vec<VNode>> = HashMap::new();
    subtrees.insert(1, parse_item("<li dj-key=\"1\"><span>a</span></li>"));
    subtrees.insert(2, parse_item("<li dj-key=\"2\"><span>b</span></li>"));
    subtrees.insert(3, parse_item("<li dj-key=\"3\"><span>c</span></li>"));

    // Reduced HTML: every item a placeholder.
    let reduced = "<ul><dj-pc-7f h=\"1\"></dj-pc-7f><dj-pc-7f h=\"2\"></dj-pc-7f><dj-pc-7f h=\"3\"></dj-pc-7f></ul>";
    let mut tree = parse_html_continue(reduced).unwrap();
    let found = splice_loop_placeholders(&mut tree, &subtrees, 0, SENTINEL).unwrap();
    assert_eq!(found, 3, "all three placeholders replaced");

    let mut spliced_ids = Vec::new();
    collect_ids(&tree, &mut spliced_ids);
    assert_eq!(
        control_ids, spliced_ids,
        "splice+re-walk dj-ids must equal a fresh full parse"
    );
    assert_eq!(
        control.to_html(),
        tree.to_html(),
        "splice+re-walk HTML must be byte-identical to a fresh full parse"
    );
}

#[test]
fn splice_continue_with_mixed_hit_miss_matches_fresh_continue() {
    // A continuing render (last_vdom present): one item changed (parse MISS →
    // real HTML in reduced), two unchanged (HITs → placeholders).
    let full_v2 = "<ul><li dj-key=\"1\"><span>a</span></li><li dj-key=\"2\"><span>CHANGED</span></li><li dj-key=\"3\"><span>c</span></li></ul>";

    // Establish an "old tree" so the counter base mirrors render_with_diff.
    reset_id_counter();
    let old = parse_html("<ul><li dj-key=\"1\"><span>a</span></li><li dj-key=\"2\"><span>b</span></li><li dj-key=\"3\"><span>c</span></li></ul>").unwrap();
    let max_old = max_djust_id_in(&old).unwrap();

    // Control: fresh continuing parse of v2 (ensure>=max+1 then continue).
    ensure_id_counter_at_least(max_old + 1);
    let counter_base = djust_vdom::get_id_counter();
    let control = parse_html_continue(full_v2).unwrap();
    let mut control_ids = Vec::new();
    collect_ids(&control, &mut control_ids);

    // Splice: items 1 + 3 from cache (placeholders), item 2 real HTML in reduced.
    let mut subtrees: HashMap<u64, Vec<VNode>> = HashMap::new();
    subtrees.insert(1, parse_item("<li dj-key=\"1\"><span>a</span></li>"));
    subtrees.insert(3, parse_item("<li dj-key=\"3\"><span>c</span></li>"));
    let reduced = "<ul><dj-pc-7f h=\"1\"></dj-pc-7f><li dj-key=\"2\"><span>CHANGED</span></li><dj-pc-7f h=\"3\"></dj-pc-7f></ul>";
    let mut tree = parse_html_continue(reduced).unwrap();
    let found = splice_loop_placeholders(&mut tree, &subtrees, counter_base, SENTINEL).unwrap();
    assert_eq!(found, 2, "two placeholders replaced");

    let mut spliced_ids = Vec::new();
    collect_ids(&tree, &mut spliced_ids);
    assert_eq!(
        control_ids, spliced_ids,
        "continuing splice ids must equal a fresh continuing parse"
    );
    assert_eq!(
        control.to_html(),
        tree.to_html(),
        "continuing HTML identical"
    );
}

// ---------------------------------------------------------------------------
// Gate-off (#1468): prove the re-walk is LOAD-BEARING.
// ---------------------------------------------------------------------------

#[test]
fn gate_off_naive_reuse_without_rewalk_collides() {
    // If we splice cached subtrees WITHOUT re-walking ids (i.e. reuse the cached
    // subtree's baked ids verbatim), two items sharing a cached subtree collide.
    // This is the bug the re-walk fixes; the splice primitive ALWAYS re-walks,
    // so we demonstrate the collision by reusing the SAME parsed subtree twice
    // and checking ids are NOT unique BEFORE a re-walk would fix them.
    reset_id_counter();
    let cached = parse_html("<li><span>A</span></li>").unwrap(); // ids 0,1
                                                                 // Two items share the same cached subtree (e.g. two identical-content rows).
    let mut tree = VNode::element("ul");
    tree.djust_id = Some(Box::<str>::from("z".to_string()));
    tree.attrs.insert("dj-id".to_string(), "z".to_string());
    tree.children.push(cached.clone());
    tree.children.push(cached.clone());
    let mut ids = Vec::new();
    collect_ids(&tree, &mut ids);
    let mut uniq = ids.clone();
    uniq.sort();
    uniq.dedup();
    assert!(
        uniq.len() < ids.len(),
        "naive verbatim reuse MUST produce duplicate dj-ids (the hazard the re-walk fixes)"
    );

    // Now re-walk via the splice primitive (no placeholders → found=0, but the
    // re-walk still runs) and confirm ids become unique + sequential.
    set_id_counter(0);
    let subtrees: HashMap<u64, Vec<VNode>> = HashMap::new();
    let found = splice_loop_placeholders(&mut tree, &subtrees, 0, SENTINEL).unwrap();
    assert_eq!(found, 0, "no placeholders in this tree");
    let mut ids2 = Vec::new();
    collect_ids(&tree, &mut ids2);
    let mut uniq2 = ids2.clone();
    uniq2.sort();
    uniq2.dedup();
    assert_eq!(
        uniq2.len(),
        ids2.len(),
        "after re-walk every dj-id is unique"
    );
}

// ---------------------------------------------------------------------------
// Validation: a missing cached subtree → Err (caller falls back to full parse).
// ---------------------------------------------------------------------------

#[test]
fn splice_errs_on_missing_cached_subtree() {
    let subtrees: HashMap<u64, Vec<VNode>> = HashMap::new(); // empty → every hash misses
    let reduced = "<ul><dj-pc-7f h=\"5\"></dj-pc-7f></ul>";
    let mut tree = parse_html_continue(reduced).unwrap();
    let res = splice_loop_placeholders(&mut tree, &subtrees, 0, SENTINEL);
    assert!(
        res.is_err(),
        "a placeholder with no cached subtree must Err"
    );
}

// ---------------------------------------------------------------------------
// Wire determinism (#1970): attrs serialize in SORTED key order so the parse-
// cache patch JSON matches the cache-OFF full-parse patch byte-for-byte
// regardless of HashMap bucket layout.
// ---------------------------------------------------------------------------

#[test]
fn attrs_serialize_in_sorted_order() {
    let mut node = VNode::element("li");
    node.djust_id = Some(Box::<str>::from("a".to_string()));
    node.attrs.insert("dj-id".to_string(), "a".to_string());
    node.attrs.insert("dj-key".to_string(), "k".to_string());
    node.attrs.insert("class".to_string(), "row".to_string());
    let json = serde_json::to_string(&node).unwrap();
    // Sorted keys: class < dj-id < dj-key.
    let pos_class = json.find("\"class\"").unwrap();
    let pos_djid = json.find("\"dj-id\"").unwrap();
    let pos_djkey = json.find("\"dj-key\"").unwrap();
    assert!(
        pos_class < pos_djid && pos_djid < pos_djkey,
        "attrs must serialize in sorted key order, got: {json}"
    );
}

// ---------------------------------------------------------------------------
// SECURITY (#1970, the adversarial-review 🔴): a per-render nonce makes the
// sentinel unforgeable. A loop item rendering a LITERAL `<dj-pc h="...">`
// (no nonce — e.g. via `|safe`) must NOT be treated as a placeholder by the
// splice, so it is preserved (never stripped/replaced).
// ---------------------------------------------------------------------------

#[test]
fn literal_unnonced_dj_pc_is_not_spliced() {
    // Reduced tree: one REAL placeholder (`dj-pc-7f`, this render's nonce) plus
    // a sibling item containing a user's LITERAL `<dj-pc h="ffff">` (no nonce).
    let reduced =
        "<ul><dj-pc-7f h=\"1\"></dj-pc-7f><li dj-key=\"2\"><dj-pc h=\"ffff\"></dj-pc>X</li></ul>";
    let mut subtrees: HashMap<u64, Vec<VNode>> = HashMap::new();
    subtrees.insert(1, parse_item("<li dj-key=\"1\"><span>a</span></li>"));

    let mut tree = parse_html_continue(reduced).unwrap();
    let found = splice_loop_placeholders(&mut tree, &subtrees, 0, SENTINEL).unwrap();
    // Only the NONCE-tagged sentinel was spliced; the literal user `<dj-pc>`
    // was left untouched (found == 1, not 2).
    assert_eq!(found, 1, "only the nonce-tagged sentinel is spliced");

    // The user's literal <dj-pc> survives in the output.
    let html = tree.to_html();
    assert!(
        html.contains("<dj-pc") && html.contains("h=\"ffff\""),
        "user's literal <dj-pc h=ffff> must be PRESERVED, got: {html}"
    );
    // And the real placeholder was replaced by the cached item.
    assert!(html.contains("dj-key=\"1\""), "real placeholder spliced");
    assert!(
        !html.contains("dj-pc-7f"),
        "no nonce-tagged sentinel remains, got: {html}"
    );
}

/// Gate-off (#1468) for the nonce: if the splice matched the BARE prefix
/// (`dj-pc`) instead of the full nonce tag, the literal user `<dj-pc>` WOULD be
/// matched — proving the nonce match is load-bearing. We simulate the
/// vulnerable behavior by passing the bare prefix as the "sentinel" and
/// asserting it (wrongly) matches the user content, which the real nonce path
/// does not.
#[test]
fn gate_off_bare_prefix_would_match_user_content() {
    let reduced = "<ul><li dj-key=\"2\"><dj-pc h=\"ffff\"></dj-pc>X</li></ul>";
    let mut subtrees: HashMap<u64, Vec<VNode>> = HashMap::new();
    // A block-level root: since #2999 the splice refuses inline-level boundary
    // roots (see `splice_refuses_inline_boundary_roots_2999`), which is not
    // what this test is about.
    subtrees.insert(0xffff, parse_item("<div>HIJACKED</div>"));
    let mut tree = parse_html_continue(reduced).unwrap();
    // Pass the BARE prefix "dj-pc" (the pre-nonce vulnerable behavior).
    let found = splice_loop_placeholders(&mut tree, &subtrees, 0, "dj-pc").unwrap();
    assert_eq!(
        found, 1,
        "bare-prefix match WOULD splice the user's literal <dj-pc> (the vuln the nonce fixes)"
    );
    // The nonce path (SENTINEL) would NOT have matched it (proven above), so the
    // nonce is load-bearing.
}

// ---------------------------------------------------------------------------
// #2999: whitespace between inline siblings is a kept " " node, and whether a
// run at an item's edge is kept depends on the item's neighbours. A cached,
// separately-parsed item cannot see them, so the splice only accepts items
// whose first and last roots are block-level elements.
// ---------------------------------------------------------------------------

#[test]
fn splice_refuses_inline_boundary_roots_2999() {
    // Full parse of `<p><b>x</b> <i>item</i> <u>y</u></p>` keeps both spaces;
    // a spliced `<i>` could not reproduce them (the reduced page's `dj-pc-*`
    // neighbour is block-level), so the splice must refuse and let
    // render_with_diff fall back to a full parse.
    for item in ["<i>item</i>", "<div>a</div> <span>b</span>", "text only"] {
        let reduced = format!("<p><b>x</b> <{SENTINEL} h=\"1\"></{SENTINEL}> <u>y</u></p>");
        let mut subtrees: HashMap<u64, Vec<VNode>> = HashMap::new();
        subtrees.insert(1, parse_item(item));
        let mut tree = parse_html_continue(&reduced).unwrap();
        assert!(
            splice_loop_placeholders(&mut tree, &subtrees, 0, SENTINEL).is_err(),
            "item {item:?} has an inline/text boundary root and must be refused"
        );
    }
}

#[test]
fn splice_of_block_items_matches_full_parse_whitespace_2999() {
    // Block-level item roots: every whitespace run at an item edge has a block
    // neighbour in the full parse too, so the spliced tree equals it.
    let item_a = "\n  <li><b>a</b> <i>1</i></li>\n";
    let item_b = "\n  <li><b>b</b> <i>2</i></li>\n";
    let full = format!("<div dj-root><ul>{item_a}{item_b}</ul></div>");
    reset_id_counter();
    let full_tree = parse_html(&full).unwrap();

    let reduced = format!(
        "<div dj-root><ul><{SENTINEL} h=\"1\"></{SENTINEL}><{SENTINEL} h=\"2\"></{SENTINEL}></ul></div>"
    );
    let mut subtrees: HashMap<u64, Vec<VNode>> = HashMap::new();
    subtrees.insert(1, parse_item(item_a.trim()));
    subtrees.insert(2, parse_item(item_b.trim()));
    let mut tree = parse_html_continue(&reduced).unwrap();
    let found = splice_loop_placeholders(&mut tree, &subtrees, 0, SENTINEL).unwrap();
    assert_eq!(found, 2);
    assert_eq!(tree.to_html(), full_tree.to_html());
    assert!(
        full_tree.to_html().contains("</b> <i"),
        "the inner inline space is kept on both paths"
    );
}

/// A cached item was parsed alone in a `<body>`; inside an `<svg>`, a `<math>` or an open
/// `<p>` it parses to something else, so the splice refuses and the page is parsed whole.
#[test]
fn splice_refuses_a_place_where_the_item_parses_differently() {
    let item = "<div>a</div>";
    for (open, close, spliced) in [
        ("<svg><g>", "</g></svg>", false),
        ("<math>", "</math>", false),
        ("<p>", "</p>", false),
        ("<section>", "</section>", true),
    ] {
        let reduced = format!("<div>{open}<{SENTINEL} h=\"1\"></{SENTINEL}>{close}</div>");
        let subtrees = HashMap::from([(1, parse_item(item))]);
        let mut tree = parse_html_continue(&reduced).unwrap();
        assert_eq!(
            splice_loop_placeholders(&mut tree, &subtrees, 0, SENTINEL).is_ok(),
            spliced,
            "{open}"
        );
    }
}
