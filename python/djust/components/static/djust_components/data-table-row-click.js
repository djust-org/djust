/**
 * djust-components Data Table — Row-level navigation handler (#1111).
 *
 * Adds keyboard accessibility (Enter / Space activate a focused row) and
 * a nested-control guard (clicks inside an interactive descendant
 * <a>/<button>/<input>/<label>/<select>/<textarea>/<details>/<summary>/<option>
 * do NOT trigger row navigation) to data_table rows that opt in via
 * the `data-table-row-clickable` marker class.
 *
 * The template tag emits one of two row shapes when row navigation is
 * enabled:
 *   1. `dj-click="<event>" dj-value-value="<row_key>"` (Option B, preferred):
 *      djust's existing event binder fires the LiveView event on
 *      bubble-phase click. This module's job is purely defensive —
 *      a click on a nested control reaches that control and its own
 *      `dj-click` (the select checkbox, the expand button), and stops at
 *      the row only when the row's `dj-click` is the one it would fire.
 *   2. `data-href="<url>"` (Option A, static URL): no `dj-click`, so
 *      this module is responsible for the navigation. On click (and on
 *      Enter / Space keydown when focused), navigate via
 *      `window.location.assign(tr.dataset.href)`. Same nested-control
 *      guard applies.
 *
 * Design notes:
 *   - CSP-strict friendly: no inline event handlers, no eval, no nonce
 *     plumbing required. The whole feature works under
 *     `script-src 'self'` once this file is served as a static asset.
 *   - Composition with selectable=True: the per-row checkbox is an
 *     <input>, so the nested-control guard automatically suppresses row
 *     navigation when clicking it. No special-case code required.
 *   - Composition with the cell-level link column (#1110): the cell
 *     <a> is also caught by the nested-control guard, so cell links
 *     "win" over row navigation — clicking the link follows the link
 *     and does NOT also fire the row event.
 *   - Auto-init on DOMContentLoaded; re-runs on djust LiveView VDOM
 *     patches via a MutationObserver, idempotent per-row via a
 *     `_dtRowClick` instance flag so repeated patches don't double-bind.
 */
(function () {
  "use strict";

  // Selectors for descendants whose clicks should NOT propagate up to
  // row-level navigation. Matches the Stage 4 brief enumeration plus
  // textarea (a non-button form control whose accidental row-nav would
  // be just as user-hostile as the others), plus details/summary/option
  // — disclosure widgets and select children that the user expects to
  // toggle/select without triggering row navigation (#1171 R3).
  var NESTED_CONTROL_SELECTOR =
    "a, button, input, label, select, textarea, details, summary, option";

  // Expose navigate via the public namespace so tests can spy on it
  // (vi.spyOn) without needing a magic underscored global. JSDOM 26+
  // marks Location.prototype.assign as non-configurable, so direct
  // interception isn't possible — going through this namespace lets
  // tests stub it cleanly. (#1171 R4)
  if (typeof window !== "undefined") {
    window.djustDataTableRowClick = window.djustDataTableRowClick || {};
    if (!window.djustDataTableRowClick.navigate) {
      window.djustDataTableRowClick.navigate = function (h) {
        window.location.assign(h);
      };
    }
  }

  // The value is normalised the way a browser reads a URL (WHATWG "basic URL
  // parser"): leading and trailing C0 controls and spaces are dropped and every
  // TAB / LF / CR is removed. The normalised text is tested, and it is what
  // navigate() receives.
  function normaliseHref(href) {
    return String(href)
      .replace(/^[\u0000-\u0020]+|[\u0000-\u0020]+$/g, "")
      .replace(/[\t\n\r]/g, "");
  }

  // The navigation target for a row's `data-href`, or "" to refuse it. The rule:
  // normalise, then refuse a protocol-relative value and any scheme other than
  // http(s). This is NOT an origin guard: an absolute http(s) URL to any host is
  // allowed on purpose, as it is in an `<a href>`.
  //   - an absolute http(s) URL: allowed;
  //   - a path with a single leading `/`, or starting with `.`: allowed;
  //   - anything else is refused.
  function safeRowHref(href) {
    if (typeof href !== "string") return "";
    var s = normaliseHref(href);
    if (/^https?:\/\//i.test(s)) return s;
    if (/^\/(?![\/\\])/.test(s) || s.charAt(0) === ".") return s;
    return "";
  }

  if (typeof window !== "undefined") {
    window.djustDataTableRowClick = window.djustDataTableRowClick || {};
    window.djustDataTableRowClick.safeRowHref = safeRowHref;
  }

  function navigateForRow(tr) {
    // Static-URL path: navigate via dataset.href.
    var href = tr.dataset && tr.dataset.href;
    if (href) {
      // Refuse a data-href value that is not a web URL or path (a javascript: URI, a
      // protocol-relative URL). Absolute http(s) URLs are allowed, so this is
      // not an origin check. Developer-controlled values from `reverse()` are
      // always either absolute or relative paths. The decision is made on the
      // browser-normalised text (safeRowHref).
      var target = safeRowHref(href);
      if (target) {
        // Dispatch through the namespace so tests can vi.spyOn() the
        // navigate property. Production path is the default function
        // installed on the namespace above.
        window.djustDataTableRowClick.navigate(target);
      }
      return true;
    }
    return false;
  }

  function bindRow(tr) {
    if (tr._dtRowClick) return;
    tr._dtRowClick = true;

    function fromNestedControl(e) {
      if (e.target === tr || !e.target.closest) return false;
      var nested = e.target.closest(NESTED_CONTROL_SELECTOR);
      return !!nested && tr.contains(nested);
    }

    // djust's delegated listener, above the row, fires the nearest dj-copy or
    // dj-click. On the way up, stop a nested control's click there only when
    // that would be the row's: the control has had the click by now, and one
    // with its own directive (the select checkbox, the expand button) still
    // needs it to reach the listener.
    tr.addEventListener("click", function (e) {
      if (fromNestedControl(e) && e.target.closest("[dj-copy], [dj-click]") === tr) {
        e.stopPropagation();
      }
    });

    // Capture-phase click on the row: a nested control's click is not a row
    // click, so it does not navigate.
    tr.addEventListener(
      "click",
      function (e) {
        if (fromNestedControl(e)) return;

        // Static-URL navigation. (For dj-click rows, this is a no-op
        // because dataset.href isn't set.)
        navigateForRow(tr);
      },
      true /* capture */
    );

    // Keyboard activation: Enter and Space when the row is focused
    // synthesise a click. The click then re-enters the handler above
    // with `e.target === tr`, so the nested-control guard doesn't trip
    // and the navigation (or dj-click) fires normally.
    tr.addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " " || e.key === "Spacebar") {
        // Only fire when the row itself is the active element — don't
        // hijack Space when the user is typing into a nested input.
        if (document.activeElement !== tr) return;
        e.preventDefault();
        tr.click();
      }
    });
  }

  function initWrapper(wrapper) {
    var rows = wrapper.querySelectorAll("tr.data-table-row-clickable");
    rows.forEach(bindRow);
  }

  function initAll() {
    document.querySelectorAll(".data-table-wrapper").forEach(initWrapper);
    // Also support tables that aren't wrapped (defensive).
    document
      .querySelectorAll("tr.data-table-row-clickable")
      .forEach(bindRow);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }

  // Re-init on djust LiveView patches that insert new rows.
  if (typeof MutationObserver !== "undefined") {
    var observer = new MutationObserver(function (mutations) {
      var shouldInit = false;
      for (var i = 0; i < mutations.length; i++) {
        if (mutations[i].addedNodes.length) {
          shouldInit = true;
          break;
        }
      }
      if (shouldInit) initAll();
    });
    if (document.body) {
      observer.observe(document.body, { childList: true, subtree: true });
    }
  }

  // Expose for tests and for explicit re-init from app code. Merge
  // onto the namespace (the navigate property was already set up at
  // module top so the closure can call it via the namespace).
  if (typeof window !== "undefined") {
    window.djustDataTableRowClick = window.djustDataTableRowClick || {};
    window.djustDataTableRowClick.initAll = initAll;
    window.djustDataTableRowClick.initWrapper = initWrapper;
    window.djustDataTableRowClick.bindRow = bindRow;
  }
})();
