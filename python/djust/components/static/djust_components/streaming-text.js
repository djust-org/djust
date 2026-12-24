/**
 * Streaming Text — client-side JS for incremental text rendering.
 *
 * Appends the text the view pushes to every {% streaming_text %} whose
 * `stream_event` the push names, e.g. `self.push_event("stream_chunk",
 * {"chunk": "Hello"})`; `{"replace": "..."}` sets the whole text. Supports
 * auto-scroll. The client delivers every server push as one
 * `djust:push_event` on `window` with `{event, payload}`; the elements are
 * looked up when it arrives, so one a patch has just inserted needs no setup.
 */
(function () {
  "use strict";
  if (window._djStreamingText) return; // loaded twice: each chunk once
  window._djStreamingText = true;

  function receive(el, detail) {
    const contentEl = el.querySelector(".dj-streaming-text__content");
    if (!contentEl) return;
    const chunk = detail.chunk || detail.text || "";
    if (chunk) {
      contentEl.textContent += chunk;
    }
    // Replace mode (full text update)
    if (detail.replace !== undefined) {
      contentEl.textContent = detail.replace;
    }
    // Auto-scroll to bottom
    if (el.dataset.autoScroll === "true") {
      el.scrollTop = el.scrollHeight;
    }
  }

  window.addEventListener("djust:push_event", function (e) {
    const push = e.detail || {};
    document.querySelectorAll(".dj-streaming-text").forEach(function (el) {
      if (push.event && el.dataset.streamEvent === push.event) receive(el, push.payload || {});
    });
  });
})();
