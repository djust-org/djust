//! Regression test for #1260: VDOM diff/patch round-trip fails on
//! mixed keyed/unkeyed siblings under reorder + count-change.
//!
//! Audit context: docs/vdom/AUDIT-2026-04-30.md weaknesses #5 + #6
//! upgraded from yellow (warnings only) to red (real correctness bug)
//! after the proptest fuzz_test::round_trip_correctness shrunk to the
//! minimal failing case captured below.
//!
//! The bug: when the surviving keyed child is the SOLE entry in its
//! group, the LIS-skip optimisation in `diff_keyed_children` decided
//! it was "in place" because a single-element LIS is trivially of
//! length one. With unkeyed siblings interleaved, the keyed child's
//! absolute position changed but no `MoveChild` was emitted. Other
//! patches (remove/move of unkeyed siblings) couldn't re-position
//! the keyed child, so the round-trip diverged.
//!
//! The fix: when any unkeyed siblings are interleaved with keyed
//! siblings (the mixed case), `diff_keyed_children` always emits
//! `MoveChild` for surviving keyed children whose `old_idx != new_idx`
//! — the LIS-skip optimisation only stays safe in fully-keyed lists.

use djust_vdom::diff::{diff_nodes, sync_ids};
use djust_vdom::patch::apply_patches;
use djust_vdom::{
    ensure_id_counter_at_least, max_djust_id_in, parse_html, parse_html_continue, Patch, VNode,
};
use std::collections::HashMap;

/// Structural equality check ignoring djust_id (mirrors fuzz_test.rs helper).
fn structurally_equal(a: &VNode, b: &VNode) -> bool {
    if a.tag != b.tag || a.text != b.text {
        return false;
    }
    let a_attrs: HashMap<String, String> = a
        .attrs
        .iter()
        .filter(|(k, _)| k.as_str() != "dj-id")
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    let b_attrs: HashMap<String, String> = b
        .attrs
        .iter()
        .filter(|(k, _)| k.as_str() != "dj-id")
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    if a_attrs != b_attrs {
        return false;
    }
    if a.children.len() != b.children.len() {
        return false;
    }
    a.children
        .iter()
        .zip(b.children.iter())
        .all(|(ca, cb)| structurally_equal(ca, cb))
}

/// Recursively assign synthetic djust_ids (mirrors fuzz_test.rs helper).
fn assign_ids(node: &mut VNode, counter: &mut u64) {
    node.djust_id = Some(format!("t{}", counter).into());
    *counter += 1;
    for child in &mut node.children {
        assign_ids(child, counter);
    }
}

/// Build the proptest-shrunk minimal reproducer for #1260.
///
///   tree_a:
///     <section>
///       #text "A"   (unkeyed)
///       #text "A"   (unkeyed)
///       #text "A"   (unkeyed)
///       #text "a"   (unkeyed)
///       <div key="f"/>
///
///   tree_b:
///     <section>
///       <div key="f"/>   (moved to front)
///       #text "A"        (unkeyed)
///       #text "a"        (unkeyed)
///
/// The keyed `<div key="f">` moves from position 4 to position 0 while
/// the count of unkeyed siblings drops from 4 to 2. The diff must
/// emit a `MoveChild` for the keyed `<div>` (or otherwise produce
/// patches that yield a structurally-equal `tree_b`).
fn build_trees() -> (VNode, VNode) {
    let tree_a = VNode::element("section").with_children(vec![
        VNode::text("A"),
        VNode::text("A"),
        VNode::text("A"),
        VNode::text("a"),
        VNode::element("div").with_key("f"),
    ]);

    let tree_b = VNode::element("section").with_children(vec![
        VNode::element("div").with_key("f"),
        VNode::text("A"),
        VNode::text("a"),
    ]);

    (tree_a, tree_b)
}

#[test]
fn issue_1260_mixed_keyed_unkeyed_reorder_round_trip() {
    let (mut tree_a, mut tree_b) = build_trees();

    // Mirror fuzz_test.rs: assign synthetic djust_ids to every node so
    // apply_patches can resolve nodes by id after structural shifts.
    let mut counter = 0u64;
    assign_ids(&mut tree_a, &mut counter);
    assign_ids(&mut tree_b, &mut counter);

    let patches = diff_nodes(&tree_a, &tree_b, &[]);
    let mut applied = tree_a.clone();
    apply_patches(&mut applied, &patches);

    assert!(
        structurally_equal(&applied, &tree_b),
        "round-trip failed for #1260\nA: {:#?}\nB: {:#?}\nPatches: {:#?}\nApplied: {:#?}",
        tree_a,
        tree_b,
        patches,
        applied,
    );
}

#[test]
fn issue_1260_keyed_div_must_emit_move_child() {
    // Asserts the *cause*, not just the symptom: under mixed siblings
    // the surviving keyed `<div key="f">` MUST receive a MoveChild
    // patch. Before the fix, the LIS-skip optimisation suppressed it.
    let (mut tree_a, mut tree_b) = build_trees();

    let mut counter = 0u64;
    assign_ids(&mut tree_a, &mut counter);
    let keyed_old_id = tree_a.children[4].djust_id.clone();
    assign_ids(&mut tree_b, &mut counter);

    let patches = diff_nodes(&tree_a, &tree_b, &[]);

    let move_for_keyed = patches.iter().any(|p| {
        matches!(
            p,
            Patch::MoveChild { child_d, to, .. }
                if child_d.as_deref() == keyed_old_id.as_deref() && *to == 0
        )
    });
    assert!(
        move_for_keyed,
        "expected MoveChild(child_d={:?}, to=0) for the keyed <div key=\"f\">. \
         Without it the LIS-skip optimisation strands the keyed sibling at the \
         wrong position when unkeyed siblings are interleaved. Patches: {:#?}",
        keyed_old_id, patches,
    );
}

/// Symmetric variant: the keyed child moves from front to BACK while
/// unkeyed siblings shrink. Same bug class, opposite direction.
#[test]
fn issue_1260_keyed_to_back_with_unkeyed_shrink() {
    let mut tree_a = VNode::element("section").with_children(vec![
        VNode::element("div").with_key("k"),
        VNode::text("X"),
        VNode::text("Y"),
        VNode::text("Z"),
    ]);
    let mut tree_b = VNode::element("section")
        .with_children(vec![VNode::text("X"), VNode::element("div").with_key("k")]);

    let mut counter = 0u64;
    assign_ids(&mut tree_a, &mut counter);
    assign_ids(&mut tree_b, &mut counter);

    let patches = diff_nodes(&tree_a, &tree_b, &[]);
    let mut applied = tree_a.clone();
    apply_patches(&mut applied, &patches);

    assert!(
        structurally_equal(&applied, &tree_b),
        "round-trip failed (keyed-to-back).\nA: {:#?}\nB: {:#?}\nPatches: {:#?}\nApplied: {:#?}",
        tree_a,
        tree_b,
        patches,
        applied,
    );
}

/// Two surviving keyed children with unkeyed siblings — both keyed
/// nodes change absolute position even though their RELATIVE order
/// among keyed siblings is preserved (so LIS would skip both of them).
#[test]
fn issue_1260_two_keyed_in_lis_with_unkeyed_shrink() {
    // old: [u-A, u-B, k-1, u-C, k-2]
    // new: [k-1, k-2, u-A]
    // Both keyed nodes remain in the same relative order (k-1 before k-2)
    // — LIS=[0,1] would mark both as "in place" — yet both moved
    // absolute positions.
    let mut tree_a = VNode::element("section").with_children(vec![
        VNode::text("A"),
        VNode::text("B"),
        VNode::element("div").with_key("k1"),
        VNode::text("C"),
        VNode::element("div").with_key("k2"),
    ]);
    let mut tree_b = VNode::element("section").with_children(vec![
        VNode::element("div").with_key("k1"),
        VNode::element("div").with_key("k2"),
        VNode::text("A"),
    ]);

    let mut counter = 0u64;
    assign_ids(&mut tree_a, &mut counter);
    assign_ids(&mut tree_b, &mut counter);

    let patches = diff_nodes(&tree_a, &tree_b, &[]);
    let mut applied = tree_a.clone();
    apply_patches(&mut applied, &patches);

    assert!(
        structurally_equal(&applied, &tree_b),
        "round-trip failed (two keyed in LIS, unkeyed shrink).\n\
         A: {:#?}\nB: {:#?}\nPatches: {:#?}\nApplied: {:#?}",
        tree_a,
        tree_b,
        patches,
        applied,
    );
}

// ---------------------------------------------------------------------------
// Keyed rows with `{% if %}` blocks between them: what stays in place is one
// choice over rows AND blocks. Chosen for each kind on its own, the kept rows
// were in order and the kept blocks were in order, but a block could end up
// between the wrong two rows.
// ---------------------------------------------------------------------------

/// Two renders as the server handles them, plus a client tree that only ever
/// gets the patches.
struct Page {
    server: VNode,
    client: VNode,
}

impl Page {
    fn new(html: &str) -> Self {
        let server = parse_html(html).unwrap();
        Page {
            client: server.clone(),
            server,
        }
    }

    fn render(&mut self, html: &str) -> Vec<Patch> {
        ensure_id_counter_at_least(max_djust_id_in(&self.server).unwrap_or(0) + 1);
        let mut new = parse_html_continue(html).unwrap();
        let patches = djust_vdom::diff(&self.server, &new);
        apply_patches(&mut self.client, &patches);
        sync_ids(&self.server, &mut new);
        self.server = new;
        assert!(
            structurally_equal(&self.client, &self.server),
            "the patched page differs from the render\nwant {html}\ngot  {}\npatches {patches:?}",
            self.client.to_html(),
        );
        patches
    }
}

/// `{% for r in rows %}{% if r is odd %}<h3>{% endif %}<p dj-key>{% endfor %}`,
/// or with the block after the row.
fn rows_with_headers(rows: &[u64], block_first: bool) -> String {
    let mut html = String::from("<div dj-root>");
    for (i, row) in rows.iter().enumerate() {
        let header = if row % 2 == 1 {
            format!("<h3>s{row}</h3>")
        } else {
            String::new()
        };
        let block = format!("<!--dj-if id=\"if-{i}\"-->{header}<!--/dj-if-->");
        let item = format!("<p dj-key=\"{row}\">t{row}</p>");
        html += &if block_first {
            block + &item
        } else {
            item + &block
        };
    }
    html + "</div>"
}

#[test]
fn keyed_rows_keep_their_order_around_if_blocks() {
    for block_first in [true, false] {
        for (old, new) in [
            (vec![1, 2, 3], vec![2, 3]),       // delete the first row
            (vec![1, 2, 3], vec![1, 3]),       // delete one in the middle
            (vec![1, 2, 3], vec![5, 1, 2, 3]), // prepend
            (vec![1, 2, 3], vec![3, 1, 2]),    // reorder
        ] {
            let mut page = Page::new(&rows_with_headers(&old, block_first));
            page.render(&rows_with_headers(&new, block_first));
            // And back: the ids the server kept are the ones on the page.
            page.render(&rows_with_headers(&old, block_first));
        }
    }
}

#[test]
fn a_block_that_fills_before_keyed_rows_moves_nothing() {
    let page = |banner: &str| {
        format!(
            "<div dj-root><!--dj-if id=\"if-0\"-->{banner}<!--/dj-if-->\
             <p dj-key=\"1\">a</p><p dj-key=\"2\">b</p>\
             <!--dj-if id=\"if-1\"--><i>x</i><!--/dj-if--></div>"
        )
    };
    let patches = Page::new(&page("")).render(&page("<b>new</b>"));
    assert!(
        matches!(patches.as_slice(), [Patch::InsertChild { index: 1, .. }]),
        "only the banner is inserted: {patches:?}"
    );
}

#[test]
fn random_keyed_rows_unkeyed_siblings_and_blocks_round_trip() {
    let mut state = 0x9E37_79B9_7F4A_7C15_u64;
    let mut below = |n: u64| {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        (state >> 11) % n
    };
    for _ in 0..500 {
        let mut html = || {
            let mut keys: Vec<u64> = (0..6).collect();
            for i in (1..6).rev() {
                keys.swap(i, below(i as u64 + 1) as usize);
            }
            let mut html = String::from("<div dj-root>");
            let present = below(7) as usize;
            for (i, key) in keys.iter().enumerate() {
                let text = below(3);
                let item = match below(3) {
                    0 => format!("<p>u{text}</p>"),
                    1 => format!("<b dj-key=\"b{key}\">{text}</b> x{text} "),
                    _ => format!("<div dj-key=\"{key}\">{text}</div>"),
                };
                let body = ["", "<i>z</i>", "<div dj-key=\"9\">k</div><i>z</i>"][below(3) as usize];
                // The markers are always there: the reference model numbers the
                // nodes of an inserted block itself, unlike the browser.
                html += &format!("<!--dj-if id=\"if-{i}\"-->{body}<!--/dj-if-->");
                if i < present {
                    html += &item;
                }
            }
            html + "</div>"
        };
        let mut page = Page::new(&html());
        for _ in 0..3 {
            page.render(&html());
        }
    }
}

#[test]
fn rows_that_share_a_key_keep_separate_ids() {
    let rows = |texts: &[&str]| {
        let rows: String = texts
            .iter()
            .map(|t| format!("<p dj-key=\"a\">{t}</p>"))
            .collect();
        format!("<div dj-root>{rows}</div>")
    };
    let mut page = Page::new(&rows(&["1", "2"]));
    page.render(&rows(&["1", "2", "3"]));
    let ids: std::collections::HashSet<_> = page
        .server
        .children
        .iter()
        .map(|row| row.djust_id.clone())
        .collect();
    assert_eq!(ids.len(), 3);
    page.render(&rows(&["1", "X", "Y"]));
}
