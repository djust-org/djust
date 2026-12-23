/**
 * Infinite Scroll — client-side IntersectionObserver trigger.
 *
 * Sends the view its load event (data-event) when the end of the list comes
 * into view: the last item of {% infinite_scroll %}, or the element itself when
 * it holds no items (InfiniteScroll placed after a list). It asks again when
 * the list has grown and its new end is still in view, and never while the
 * element is loading or finished. The browser event `djust:<data-event>` is
 * also dispatched on the element, for page scripts.
 * Respects the data-threshold rootMargin for early triggering.
 * Uses MutationObserver for LiveView compatibility.
 */
(function () {
  "use strict";

  // Same public entry point dj-click and dj-viewport use, so the event works
  // over WebSocket, SSE and HTTP-only, honours strict parameter contracts and
  // reaches the right view when several are mounted.
  function send(el, eventName, params) {
    var d = window.djust;
    if (!d || typeof d.handleEvent !== "function") return;
    var sent = params;
    if (typeof d._strictBinding === "function") {
      var strict = d._strictBinding(el, eventName, params, [], el);
      if (strict === false) return;
      if (strict) sent = strict;
    }
    if (sent === params) {
      for (var node = el; node && node !== document.body; node = node.parentElement) {
        var ds = node.dataset || {};
        if (sent.component_id === undefined && ds.componentId) sent.component_id = ds.componentId;
        if (sent.view_id === undefined && ds.djustEmbedded) sent.view_id = ds.djustEmbedded;
      }
    }
    if (typeof d._markSlotOf === "function") d._markSlotOf(sent, el);
    d.handleEvent(eventName, sent);
  }

  function initInfiniteScroll(el) {
    if (el._djInfiniteScrollInit) return;
    el._djInfiniteScrollInit = true;

    var threshold = el.getAttribute("data-threshold") || "200px";
    var target = null; // the element whose appearance means "at the end"
    var fresh = false; // observe() reports the current state once, by itself
    var askedAt = null; // how long the list was when the view was last asked

    function end() {
      var content = el.querySelector(".dj-infinite-scroll__content");
      return (content && content.lastElementChild) || el;
    }

    function length() {
      var last = end();
      return last === el ? "at " + el.offsetTop : "items " + last.parentNode.childElementCount;
    }

    function ask() {
      if (
        el.classList.contains("dj-infinite-scroll--loading") ||
        el.classList.contains("dj-infinite-scroll--finished")
      ) {
        return;
      }
      askedAt = length();
      var eventName = el.getAttribute("data-event") || "load_more";
      el.dispatchEvent(
        new CustomEvent("djust:" + eventName, {
          bubbles: true,
          detail: { event: eventName },
        })
      );
      send(el, eventName, {});
    }

    var observer = new IntersectionObserver(
      function (entries) {
        var first = fresh;
        fresh = false;
        // The first report after observe() is where the end already was: a
        // list that did not grow is not asked for again (no request loop).
        if (first && askedAt === length()) return;
        if (entries.some(function (entry) { return entry.isIntersecting; })) ask();
      },
      { rootMargin: "0px 0px " + threshold + " 0px" }
    );

    // Watch the list's current end. Called at start and after each patch.
    function watch() {
      if (target === end() && askedAt === length()) return;
      if (target) observer.unobserve(target);
      target = end();
      fresh = true;
      observer.observe(target);
    }

    el._djInfiniteScrollWatch = watch;
    // Store observer for cleanup on re-init
    el._djInfiniteScrollObserver = observer;
    watch();
  }

  // Also answer dj-hook="InfiniteScroll" as a registered hook. This script
  // initialises itself (below), so without an entry here the dj-hook runtime
  // logged a false "No hook registered" for a component that works (#2985).
  // mounted() runs the same guarded init, so it is a no-op when the
  // self-initialisation got there first. An app's own hook of this name wins,
  // in either registry (djust.hooks overrides DjustHooks, so an entry here
  // would shadow an app's window.DjustHooks.InfiniteScroll).
  window.djust = window.djust || {};
  window.djust.hooks = window.djust.hooks || {};
  if (
    !window.djust.hooks.InfiniteScroll &&
    !(window.DjustHooks && window.DjustHooks.InfiniteScroll)
  ) {
    window.djust.hooks.InfiniteScroll = {
      mounted: function () {
        initInfiniteScroll(this.el);
      },
    };
  }

  function initAll() {
    document
      .querySelectorAll('[dj-hook="InfiniteScroll"]')
      .forEach(initInfiniteScroll);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }

  // Re-initialize after LiveView patches
  new MutationObserver(function (mutations) {
    document.querySelectorAll('[dj-hook="InfiniteScroll"]').forEach(function (el) {
      if (el._djInfiniteScrollWatch) el._djInfiniteScrollWatch();
    });
    for (var i = 0; i < mutations.length; i++) {
      var added = mutations[i].addedNodes;
      for (var j = 0; j < added.length; j++) {
        var node = added[j];
        if (node.nodeType === 1) {
          if (
            node.getAttribute &&
            node.getAttribute("dj-hook") === "InfiniteScroll"
          ) {
            initInfiniteScroll(node);
          }
          if (node.querySelectorAll) {
            node
              .querySelectorAll('[dj-hook="InfiniteScroll"]')
              .forEach(initInfiniteScroll);
          }
        }
      }
    }
  }).observe(document.body, {
    childList: true,
    subtree: true,
    // The server clears the loading / finished classes with a patch.
    attributes: true,
    attributeFilter: ["class"],
  });
})();
