/**
 * Live Counter — client-side JS for animated counter updates via WebSocket.
 *
 * Shows the value the view pushes to every {% live_counter %} whose
 * `stream_event` the push names, e.g. `self.push_event("counter_update",
 * {"value": 7})`, with a roll animation. The client delivers every server push
 * as one `djust:push_event` on `window` with `{event, payload}`; the elements
 * are looked up when it arrives, so one a patch has just inserted needs no
 * setup.
 */
(function () {
  "use strict";
  if (window._djLiveCounter) return;
  window._djLiveCounter = true;

  function receive(el, payload) {
    const valueEl = el.querySelector(".dj-live-counter__value");
    const newValue = payload !== null && typeof payload === "object" ? payload.value : payload;
    if (!valueEl || newValue === undefined || newValue === null) return;

    valueEl.dataset.value = newValue;
    valueEl.textContent = String(newValue);

    // Trigger roll animation
    valueEl.classList.remove("dj-live-counter--animating");
    // Force reflow to restart animation
    void valueEl.offsetWidth;
    valueEl.classList.add("dj-live-counter--animating");
  }

  window.addEventListener("djust:push_event", function (e) {
    const push = e.detail || {};
    document.querySelectorAll(".dj-live-counter").forEach(function (el) {
      if (push.event && el.dataset.streamEvent === push.event) receive(el, push.payload);
    });
  });
})();
