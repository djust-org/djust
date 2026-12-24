/**
 * Toast Container — client-side JS for server-pushed toast notifications.
 *
 * Renders a toast in every {% server_toast_container %} on the page for each
 * `__toast__` the view pushes (`push_toast()`), with auto-dismiss and dismiss
 * buttons. The client delivers every server push as one `djust:push_event` on
 * `window` with `{event, payload}`; the containers are looked up when it
 * arrives, so one a patch has just inserted needs no setup.
 */
(function () {
  "use strict";
  if (window._djToastContainer) return; // loaded twice: one toast per push
  window._djToastContainer = true;

  function escapeHtml(str) {
    var div = document.createElement("div");
    div.textContent = str;
    return div.innerHTML;
  }

  function addToast(container, detail) {
    var maxToasts = parseInt(container.dataset.maxToasts, 10) || 5;
    var message = detail.message || "";
    var type = detail.type || "info";
    var duration = detail.duration !== undefined ? detail.duration : 3000;

    // Enforce max toasts — remove oldest
    while (container.children.length >= maxToasts) {
      container.removeChild(container.firstChild);
    }

    var toast = document.createElement("div");
    toast.className = "dj-server-toast dj-server-toast--" + escapeHtml(type);
    toast.setAttribute("role", "status");

    var msgSpan = document.createElement("span");
    msgSpan.className = "dj-server-toast__message";
    msgSpan.textContent = message;
    toast.appendChild(msgSpan);

    var dismissBtn = document.createElement("button");
    dismissBtn.className = "dj-server-toast__dismiss";
    dismissBtn.setAttribute("aria-label", "Dismiss");
    dismissBtn.innerHTML = "&times;";
    dismissBtn.addEventListener("click", function () {
      removeToast(toast);
    });
    toast.appendChild(dismissBtn);

    container.appendChild(toast);

    // Auto-dismiss
    if (duration > 0) {
      setTimeout(function () {
        removeToast(toast);
      }, duration);
    }
  }

  function removeToast(toast) {
    if (!toast.parentNode) return;
    toast.classList.add("dj-server-toast--exiting");
    setTimeout(function () {
      if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, 300);
  }

  window.addEventListener("djust:push_event", function (e) {
    if (!e.detail || e.detail.event !== "__toast__") return;
    document.querySelectorAll(".dj-toast-container[data-max-toasts]").forEach(function (container) {
      addToast(container, e.detail.payload || {});
    });
  });
})();
