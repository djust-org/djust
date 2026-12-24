/**
 * Countdown — client-side timer behavior.
 *
 * Reads the ISO 8601 target datetime from data-target, counts down
 * days/hours/minutes/seconds, and sends the view its event (data-event)
 * when the countdown reaches zero on the page. The browser event
 * `djust:<data-event>` is also dispatched on the element, for page scripts;
 * a countdown that was already over when it was rendered dispatches only
 * that one, so reloading the page does not send the view's event again.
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

  function initCountdown(el) {
    if (el._djCountdownInit) return;
    el._djCountdownInit = true;

    var target = el.getAttribute("data-target");
    if (!target) return;

    var eventName = el.getAttribute("data-event") || "";
    var targetDate = new Date(target);
    var fired = false;
    var running = targetDate.getTime() > Date.now();

    function pad(n) {
      return n < 10 ? "0" + n : String(n);
    }

    function update() {
      var now = Date.now();
      var diff = targetDate.getTime() - now;

      if (diff <= 0) {
        setValues(0, 0, 0, 0);
        if (!fired) {
          fired = true;
          if (eventName) {
            el.dispatchEvent(
              new CustomEvent("djust:" + eventName, {
                bubbles: true,
                detail: { finished: true },
              })
            );
            if (running) send(el, eventName, { finished: true });
          }
        }
        return;
      }

      var secs = Math.floor(diff / 1000);
      var days = Math.floor(secs / 86400);
      secs -= days * 86400;
      var hours = Math.floor(secs / 3600);
      secs -= hours * 3600;
      var minutes = Math.floor(secs / 60);
      secs -= minutes * 60;

      setValues(days, hours, minutes, secs);
    }

    function setValues(d, h, m, s) {
      var units = el.querySelectorAll("[data-unit]");
      for (var i = 0; i < units.length; i++) {
        var unit = units[i].getAttribute("data-unit");
        if (unit === "days") units[i].textContent = pad(d);
        else if (unit === "hours") units[i].textContent = pad(h);
        else if (unit === "minutes") units[i].textContent = pad(m);
        else if (unit === "seconds") units[i].textContent = pad(s);
      }
    }

    update();
    var interval = setInterval(function () {
      var diff = targetDate.getTime() - Date.now();
      if (diff <= 0) {
        update();
        clearInterval(interval);
      } else {
        update();
      }
    }, 1000);
  }

  // Also answer dj-hook="Countdown" as a registered hook. This script
  // initialises itself (below), so without an entry here the dj-hook runtime
  // logged a false "No hook registered" for a component that works (#2985).
  // mounted() runs the same guarded init, so it is a no-op when the
  // self-initialisation got there first. An app's own hook of this name wins,
  // in either registry (djust.hooks overrides DjustHooks, so an entry here
  // would shadow an app's window.DjustHooks.Countdown).
  window.djust = window.djust || {};
  window.djust.hooks = window.djust.hooks || {};
  if (
    !window.djust.hooks.Countdown &&
    !(window.DjustHooks && window.DjustHooks.Countdown)
  ) {
    window.djust.hooks.Countdown = {
      mounted: function () {
        initCountdown(this.el);
      },
    };
  }

  function initAll() {
    document.querySelectorAll('[dj-hook="Countdown"]').forEach(initCountdown);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }

  // Re-initialize after LiveView patches
  new MutationObserver(function (mutations) {
    for (var i = 0; i < mutations.length; i++) {
      var added = mutations[i].addedNodes;
      for (var j = 0; j < added.length; j++) {
        var node = added[j];
        if (node.nodeType === 1) {
          if (node.getAttribute && node.getAttribute("dj-hook") === "Countdown") {
            initCountdown(node);
          }
          if (node.querySelectorAll) {
            node.querySelectorAll('[dj-hook="Countdown"]').forEach(initCountdown);
          }
        }
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
})();
