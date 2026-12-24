/**
 * djust-components Data Table Pro — Client-side enhancements.
 *
 * Handles column resize, column reorder, column visibility toggle,
 * and inline cell editing activation. A column reorder is sent to the
 * view, which renders the new order; resizing runs entirely in the browser.
 *
 * Auto-initializes on DOMContentLoaded and observes for dynamically
 * inserted tables (djust LiveView patches).
 */
(function () {
  "use strict";

  // ── Column Resize ──────────────────────────────────────────────

  function initResize(wrapper) {
    if (wrapper._dtResize) return;
    wrapper._dtResize = true;

    const table = wrapper.querySelector("table.data-table");
    if (!table) return;

    const headers = table.querySelectorAll("th[data-resizable]");
    headers.forEach(function (th) {
      const handle = document.createElement("div");
      handle.className = "data-table-resize-handle";
      th.appendChild(handle);

      let startX, startWidth;

      handle.addEventListener("mousedown", function (e) {
        e.preventDefault();
        e.stopPropagation();
        startX = e.clientX;
        startWidth = th.offsetWidth;
        handle.classList.add("resizing");

        function onMove(ev) {
          const dx = ev.clientX - startX;
          const newWidth = Math.max(40, startWidth + dx);
          th.style.width = newWidth + "px";
          th.style.minWidth = newWidth + "px";
        }

        function onUp() {
          handle.classList.remove("resizing");
          document.removeEventListener("mousemove", onMove);
          document.removeEventListener("mouseup", onUp);
        }

        document.addEventListener("mousemove", onMove);
        document.addEventListener("mouseup", onUp);
      });
    });
  }

  // ── Column Reorder ─────────────────────────────────────────────

  /** Send `value` through the hidden button of `wrapper` that carries the event. */
  function sendEvent(wrapper, triggerClass, value) {
    const trigger = wrapper.querySelector("." + triggerClass);
    if (!trigger) return;
    trigger.setAttribute("dj-value-value", value);
    trigger.click();
  }

  // The server draws the new order (as it does the visible columns below): cells
  // moved here would be put back, one by one, by the next update of their row.
  // The listeners are on the wrapper because an update may add header cells.
  function initReorder(wrapper) {
    if (wrapper._dtReorder) return;
    wrapper._dtReorder = true;

    let dragged = null;
    const headerOf = function (e) {
      const th = e.target.closest ? e.target.closest("th[draggable='true']") : null;
      return th && wrapper.contains(th) ? th : null;
    };

    wrapper.addEventListener("dragstart", function (e) {
      dragged = headerOf(e);
      if (!dragged) return;
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", dragged.getAttribute("data-col-key") || "");
      dragged.style.opacity = "0.5";
    });

    wrapper.addEventListener("dragover", function (e) {
      const th = headerOf(e);
      if (!dragged || !th) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      th.classList.add("drag-over");
    });

    wrapper.addEventListener("dragleave", function (e) {
      const th = headerOf(e);
      if (th) th.classList.remove("drag-over");
    });

    wrapper.addEventListener("drop", function (e) {
      const th = headerOf(e);
      if (!dragged || !th) return;
      e.preventDefault();
      if (dragged === th) return;
      const headers = Array.from(wrapper.querySelectorAll("th[draggable='true'][data-col-key]"));
      const to = headers.indexOf(th);
      headers.splice(headers.indexOf(dragged), 1);
      headers.splice(to, 0, dragged);
      const order = headers.map(function (h) { return h.getAttribute("data-col-key"); });
      sendEvent(wrapper, "data-table-reorder-trigger", order.join(","));
    });

    wrapper.addEventListener("dragend", function () {
      if (dragged) dragged.style.opacity = "";
      dragged = null;
      wrapper.querySelectorAll("th.drag-over").forEach(function (th) {
        th.classList.remove("drag-over");
      });
    });
  }

  // ── Column Visibility ──────────────────────────────────────────

  function initVisibility(wrapper) {
    if (wrapper._dtVisibility) return;
    wrapper._dtVisibility = true;

    var btn = wrapper.querySelector(".data-table-visibility-btn");
    var menu = wrapper.querySelector(".data-table-visibility-menu");
    if (!btn || !menu) return;

    btn.addEventListener("click", function (e) {
      e.stopPropagation();
      menu.classList.toggle("open");
    });

    document.addEventListener("click", function () {
      menu.classList.remove("open");
    });

    menu.addEventListener("click", function (e) {
      e.stopPropagation();
    });

    menu.addEventListener("change", function () {
      const visible = Array.from(menu.querySelectorAll("input[type='checkbox']"))
        .filter(function (box) { return box.checked; })
        .map(function (box) { return box.getAttribute("data-col-key"); });
      sendEvent(wrapper, "data-table-visibility-trigger", visible.join(","));
    });
  }

  // ── Density Toggle ─────────────────────────────────────────────

  function initDensity(wrapper) {
    if (wrapper._dtDensity) return;
    wrapper._dtDensity = true;

    var btns = wrapper.querySelectorAll(".data-table-density-btn");
    if (!btns.length) return;

    btns.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var table = wrapper.querySelector("table.data-table");
        if (!table) return;

        var density = btn.getAttribute("data-density");
        // Remove all density classes
        table.classList.remove("data-table-compact", "data-table-spacious");
        if (density === "compact") {
          table.classList.add("data-table-compact");
        } else if (density === "spacious") {
          table.classList.add("data-table-spacious");
        }

        // Update active state
        btns.forEach(function (b) { b.classList.remove("active"); });
        btn.classList.add("active");
      });
    });
  }

  // ── Inline Cell Editing (activation) ───────────────────────────

  function initInlineEdit(wrapper) {
    if (wrapper._dtInlineEdit) return;
    wrapper._dtInlineEdit = true;

    var table = wrapper.querySelector("table.data-table");
    if (!table) return;

    table.addEventListener("click", function (e) {
      var td = e.target.closest("td[data-editable='true']");
      if (!td || td.querySelector("input")) return;

      var currentValue = td.textContent.trim();
      var colKey = td.getAttribute("data-col-key");
      var rowKey = td.closest("tr").getAttribute("data-row-key");
      var editEvent = wrapper.getAttribute("data-edit-event");

      td.classList.add("data-table-cell-editing");
      var input = document.createElement("input");
      input.type = "text";
      input.value = currentValue;
      td.textContent = "";
      td.appendChild(input);
      input.focus();
      input.select();

      function finish(save) {
        var newValue = input.value;
        td.classList.remove("data-table-cell-editing");
        td.textContent = save ? newValue : currentValue;

        if (save && newValue !== currentValue && editEvent) {
          // Fire edit event via hidden trigger
          var trigger = wrapper.querySelector(".data-table-edit-trigger");
          if (trigger) {
            trigger.setAttribute("dj-value-value", JSON.stringify({
              row_key: rowKey,
              column: colKey,
              value: newValue
            }));
            trigger.click();
          }
        }
      }

      input.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") { ev.preventDefault(); finish(true); }
        if (ev.key === "Escape") { ev.preventDefault(); finish(false); }
      });

      input.addEventListener("blur", function () {
        // Small delay to allow keydown to fire first
        setTimeout(function () {
          if (td.querySelector("input")) finish(false);
        }, 100);
      });
    });
  }

  // ── Keyboard Navigation ──────────────────────────────────────

  function initKeyboardNav(wrapper) {
    if (wrapper._dtKeyboard) return;
    wrapper._dtKeyboard = true;

    var table = wrapper.querySelector("table.data-table");
    if (!table) return;

    wrapper.addEventListener("keydown", function (e) {
      var active = document.activeElement;
      if (!active || !table.contains(active)) return;
      // The arrows, Enter and Escape belong to a control being edited.
      if (active.matches("input:not([type=checkbox]):not([type=button]), select, textarea") ||
          active.isContentEditable) return;

      var td = active.closest("td") || active.closest("th");
      if (!td) return;

      var tr = td.parentElement;
      var cellIdx = td.cellIndex;
      var rows = table.querySelectorAll("tbody tr:not(.data-table-detail-row):not(.data-table-group-header)");
      var rowIdx = -1;
      rows.forEach(function (r, i) { if (r === tr) rowIdx = i; });

      var targetCell = null;

      if (e.key === "ArrowRight" && td.nextElementSibling) {
        targetCell = td.nextElementSibling;
      } else if (e.key === "ArrowLeft" && td.previousElementSibling) {
        targetCell = td.previousElementSibling;
      } else if (e.key === "ArrowDown" && rowIdx >= 0 && rowIdx < rows.length - 1) {
        var nextRow = rows[rowIdx + 1];
        if (nextRow && nextRow.children[cellIdx]) targetCell = nextRow.children[cellIdx];
      } else if (e.key === "ArrowUp" && rowIdx > 0) {
        var prevRow = rows[rowIdx - 1];
        if (prevRow && prevRow.children[cellIdx]) targetCell = prevRow.children[cellIdx];
      } else if (e.key === "Enter" && td.hasAttribute("data-editable")) {
        td.click();
        e.preventDefault();
        return;
      } else if (e.key === "Escape") {
        wrapper.focus();
        return;
      }

      if (targetCell) {
        e.preventDefault();
        targetCell.setAttribute("tabindex", "-1");
        targetCell.focus();
      }
    });

    // Make cells focusable
    table.querySelectorAll("tbody td").forEach(function (td) {
      td.setAttribute("tabindex", "-1");
    });
  }

  // ── Virtual Scrolling ──────────────────────────────────────────

  function initVirtualScroll(wrapper) {
    if (wrapper._dtVirtual) return;
    wrapper._dtVirtual = true;

    var table = wrapper.querySelector("table.data-table");
    if (!table) return;

    var tbody = table.querySelector("tbody");
    if (!tbody) return;

    var rowHeight = parseInt(wrapper.getAttribute("data-virtual-row-height") || "40", 10);
    var buffer = parseInt(wrapper.getAttribute("data-virtual-buffer") || "5", 10);
    var allRows = Array.from(tbody.querySelectorAll("tr"));
    if (allRows.length < 50) return; // Only activate for 50+ rows

    var totalHeight = allRows.length * rowHeight;
    var viewport = document.createElement("div");
    viewport.className = "data-table-virtual-viewport";
    viewport.style.maxHeight = (rowHeight * 20) + "px";
    viewport.style.overflowY = "auto";
    viewport.style.position = "relative";

    var spacer = document.createElement("div");
    spacer.style.height = totalHeight + "px";
    spacer.style.position = "relative";

    // Move table into viewport
    table.parentNode.insertBefore(viewport, table);
    viewport.appendChild(spacer);
    spacer.appendChild(table);

    allRows.forEach(function (row) { row.style.display = "none"; });

    function render() {
      var scrollTop = viewport.scrollTop;
      var viewportH = viewport.clientHeight;
      var startIdx = Math.max(0, Math.floor(scrollTop / rowHeight) - buffer);
      var endIdx = Math.min(allRows.length, Math.ceil((scrollTop + viewportH) / rowHeight) + buffer);

      allRows.forEach(function (row, i) {
        if (i >= startIdx && i < endIdx) {
          row.style.display = "";
          row.style.position = "absolute";
          row.style.top = (i * rowHeight) + "px";
          row.style.width = "100%";
        } else {
          row.style.display = "none";
        }
      });
    }

    viewport.addEventListener("scroll", render);
    render();
  }

  // ── State Persistence ──────────────────────────────────────────

  function initPersistence(wrapper) {
    if (wrapper._dtPersist) return;
    wrapper._dtPersist = true;

    var key = wrapper.getAttribute("data-persist-key");
    if (!key) return;

    var storageKey = "dt_state_" + key;

    // Restore state
    try {
      var saved = JSON.parse(localStorage.getItem(storageKey) || "null");
      if (saved) {
        // Apply density
        if (saved.density) {
          var table = wrapper.querySelector("table.data-table");
          if (table) {
            table.classList.remove("data-table-compact", "data-table-spacious");
            if (saved.density === "compact") table.classList.add("data-table-compact");
            if (saved.density === "spacious") table.classList.add("data-table-spacious");
          }
        }
      }
    } catch (e) { /* ignore */ }

    // Observe changes and save
    var observer = new MutationObserver(function () {
      try {
        var table = wrapper.querySelector("table.data-table");
        var state = {};
        if (table) {
          if (table.classList.contains("data-table-compact")) state.density = "compact";
          else if (table.classList.contains("data-table-spacious")) state.density = "spacious";
          else state.density = "comfortable";
        }
        // Save visible columns
        var visCheckboxes = wrapper.querySelectorAll(".data-table-visibility-menu input[type='checkbox']");
        if (visCheckboxes.length) {
          state.visible = [];
          visCheckboxes.forEach(function (cb) {
            if (cb.checked) state.visible.push(cb.getAttribute("data-col-key"));
          });
        }
        localStorage.setItem(storageKey, JSON.stringify(state));
      } catch (e) { /* ignore */ }
    });
    observer.observe(wrapper, { attributes: true, subtree: true, attributeFilter: ["class"] });
  }

  // ── Init all features on a wrapper ─────────────────────────────

  function initDataTable(wrapper) {
    if (wrapper.hasAttribute("data-resizable")) initResize(wrapper);
    if (wrapper.hasAttribute("data-reorderable")) initReorder(wrapper);
    if (wrapper.querySelector(".data-table-visibility-btn")) initVisibility(wrapper);
    if (wrapper.querySelector(".data-table-density-btn")) initDensity(wrapper);
    if (wrapper.hasAttribute("data-edit-event")) initInlineEdit(wrapper);
    if (wrapper.hasAttribute("data-keyboard-nav")) initKeyboardNav(wrapper);
    if (wrapper.hasAttribute("data-virtual-scroll")) initVirtualScroll(wrapper);
    if (wrapper.hasAttribute("data-persist-key")) initPersistence(wrapper);
  }

  function initAll() {
    document.querySelectorAll(".data-table-wrapper").forEach(initDataTable);
  }

  // Init on load
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }

  // Re-init on djust LiveView patches (MutationObserver)
  var observer = new MutationObserver(function (mutations) {
    var shouldInit = false;
    mutations.forEach(function (m) {
      if (m.addedNodes.length) shouldInit = true;
    });
    if (shouldInit) initAll();
  });
  observer.observe(document.body, { childList: true, subtree: true });
})();
