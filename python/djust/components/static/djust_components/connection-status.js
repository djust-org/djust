/**
 * Connection Status Bar — follows the connection state client.js keeps on <body>:
 * the class `dj-disconnected` while the WebSocket or SSE stream is down,
 * `dj-connected` once it is open. (The client dispatches no event when the
 * connection drops.)
 *
 * Shows/hides a slim bar based on WebSocket connection state:
 * - Hidden when connected
 * - Yellow "Reconnecting..." when disconnected
 * - Green "Reconnected" flash on recovery
 *
 * Hidden is the ``hidden`` attribute the server renders, not an inline style
 * (a strict Content-Security-Policy refuses one, #4139).
 */
(function () {
  "use strict";

  function initConnectionStatus(el) {
    if (el._djConnectionStatus) return;
    el._djConnectionStatus = true;
    const reconnectingText = el.dataset.reconnectingText || "Reconnecting...";
    const connectedText = el.dataset.connectedText || "Reconnected";
    const textEl = el.querySelector(".dj-connection-status__text");
    let hideTimeout = null;

    function showReconnecting() {
      if (hideTimeout) { clearTimeout(hideTimeout); hideTimeout = null; }
      el.hidden = false;
      el.classList.remove("dj-connection-status--connected");
      el.classList.add("dj-connection-status--reconnecting");
      if (textEl) textEl.textContent = reconnectingText;
    }

    function showConnected() {
      el.classList.remove("dj-connection-status--reconnecting");
      el.classList.add("dj-connection-status--connected");
      if (textEl) textEl.textContent = connectedText;
      // Flash then hide after 2 seconds
      hideTimeout = setTimeout(function () {
        el.classList.remove("dj-connection-status--connected");
        el.hidden = true;
        hideTimeout = null;
      }, 2000);
    }

    let down = false;

    function follow() {
      const classes = document.body.classList;
      if (!down && classes.contains("dj-disconnected")) {
        down = true;
        showReconnecting();
      } else if (down && classes.contains("dj-connected")) {
        down = false;
        showConnected();
      }
    }

    const observer = new MutationObserver(function () {
      if (!el.isConnected) { observer.disconnect(); el._djConnectionStatus = false; return; }
      follow();
    });
    observer.observe(document.body, { attributes: true, attributeFilter: ["class"] });
    follow();
  }

  function initAll() {
    document.querySelectorAll(".dj-connection-status").forEach(initConnectionStatus);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }

  // Re-initialize after LiveView patches
  new MutationObserver(function (mutations) {
    for (const m of mutations) {
      for (const node of m.addedNodes) {
        if (node.nodeType === 1) {
          if (node.classList && node.classList.contains("dj-connection-status")) {
            initConnectionStatus(node);
          }
          node.querySelectorAll && node.querySelectorAll(".dj-connection-status").forEach(initConnectionStatus);
        }
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
})();
