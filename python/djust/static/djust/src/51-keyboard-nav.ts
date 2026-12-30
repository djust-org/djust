// ============================================================================
// keyboard-nav — keyboard interaction for djust-native components (#1522)
// ============================================================================
//
// Adds W3C ARIA Authoring-Practices keyboard behavior to the four
// djust-native templatetag components (the `dj-*` class family emitted by
// python/djust/components/templatetags/djust_components.py):
//
//   - Modal / dialog  — focus trap (Tab / Shift+Tab wrap) + Esc-to-close.
//   - Tablist         — ArrowLeft/Right roving tabindex + Home/End.
//   - Accordion       — ArrowUp/Down focus movement + Home/End.
//   - Dropdown menu   — ArrowUp/Down roving + Home/End + type-ahead +
//                       Esc-to-close, for both `{% dropdown %}` (.dj-dropdown)
//                       and `{% dropdown_menu %}` (.dj-dropdown-menu), over
//                       menuitem / menuitemradio / menuitemcheckbox items.
//
// A native `<dialog>` modal (`{% modal native=True %}`) opened with
// showModal() keeps the browser's own Escape (cancel → close, which
// 35-dj-dialog.js reports to the server); the focus trap and return focus
// apply to it as to the <div> modal.
//
// CSP-strict (Action #183): one delegated `keydown` listener on `document`
// — no inline <script>, no inline handlers. Delegation survives morphdom
// re-renders for free (the listener stays on `document`). A single
// document-level MutationObserver handles the one thing delegation cannot:
// moving focus into a modal when it appears, and restoring focus to the
// previously-focused element when it is removed.
//
// The Bootstrap-flavoured `_simple.py` component classes (data-bs-toggle
// markup) are intentionally OUT OF SCOPE — those are Bootstrap-JS driven.

(function () {
    // Selector for keyboard-reachable controls, in DOM order.
    const FOCUSABLE_SELECTOR = [
        'a[href]',
        'button:not([disabled])',
        'input:not([disabled])',
        'select:not([disabled])',
        'textarea:not([disabled])',
        '[tabindex]:not([tabindex="-1"])',
    ].join(',');

    // Stack of the dialogs in the page (top = most recently added). A closed one
    // that is only hidden is on it too: _topDialog() skips it. Each entry: { el: <dialog element>, returnFocus: <element|null> }.
    const _dialogStack: any[] = [];

    // The last element focused outside any dialog. A native <dialog> may
    // already hold focus when the presence observer sees it (showModal()
    // moves focus in), so this, not activeElement, is where focus returns.
    // Seeded from the core's tracker (13c-chunk-loader.js, #4320): loaded as a
    // chunk after a patch rendered the first modal, this module starts after
    // the opener lost focus to the dialog. (No `x ? y : z` here: the chunk
    // build reads `name :` as an object key and would not rewrite it.)
    let _lastOutsideFocus: HTMLElement | null = null;
    if (typeof _djustOutsideFocus !== 'undefined') _lastOutsideFocus = _djustOutsideFocus as HTMLElement | null;

    // -----------------------------------------------------------------------
    // Helpers
    // -----------------------------------------------------------------------

    // An open native <dialog> shown with showModal(): the browser owns Escape.
    function _isNativeModal(el: HTMLElement) {
        return !!el && el.tagName === 'DIALOG' && (el as HTMLDialogElement).open === true;
    }

    function _isDialog(el: HTMLElement) {
        if (!el || el.nodeType !== 1) return false;
        return el.getAttribute('role') === 'dialog' ||
            (el.classList && el.classList.contains('dj-modal'));
    }

    // All keyboard-reachable descendants of `container`, in DOM order.
    // jsdom has no layout engine, so we deliberately do NOT filter on
    // `offsetParent` / computed visibility — that would be unreliable in
    // tests and is a best-effort filter at most in real browsers.
    function _focusable(container: HTMLElement) {
        return Array.prototype.slice.call(
            container.querySelectorAll(FOCUSABLE_SELECTOR)
        );
    }

    // Dispatch a server event by reading the event name off an element's
    // `dj-click` attribute.
    //
    // #1706: read the published alias `globalThis.djust.handleEvent`, NOT the
    // bare `handleEvent` symbol. `handleEvent` is declared in
    // 11-event-handler.js inside the double-load-guard `else {}` block
    // (block-scoped); this module runs at bundle top level, OUTSIDE that
    // block, so the bare reference is out of scope even unminified and throws
    // ReferenceError under terser-minified bundles. Same class as #1676 /
    // #1688.
    function _dispatchFrom(el: HTMLElement) {
        if (!el) return false;
        const name = el.getAttribute('dj-click');
        if (!name) return false;
        const _handleEvent = globalThis.djust && globalThis.djust.handleEvent;
        if (typeof _handleEvent === 'function') {
            _handleEvent(name, { _targetElement: el });
            return true;
        }
        return false;
    }

    // Whether `el` is displayed. Many dialogs stay in the page while closed: a
    // theme modal under a `hidden` backdrop, a popover with `visibility: hidden`.
    function _isShown(el: HTMLElement) {
        if (typeof el.checkVisibility === 'function') {
            return el.checkVisibility({ visibilityProperty: true });
        }
        const view = el.ownerDocument.defaultView;
        if (view!.getComputedStyle(el).visibility === 'hidden') return false;
        for (let node: HTMLElement | null = el; node; node = node.parentElement) {
            if (view!.getComputedStyle(node).display === 'none') return false;
        }
        return true;
    }

    // The dialog that gets a key pressed on `target`: the top-most open one, or
    // null. A non-modal dialog (a popover) gets only keys pressed inside it.
    function _topDialog(target: any) {
        for (let i = _dialogStack.length - 1; i >= 0; i--) {
            const el = _at(_dialogStack, i).el;
            const modal = el.getAttribute('aria-modal') === 'true' ||
                el.classList.contains('dj-modal') || _isNativeModal(el);
            if ((modal || el.contains(target)) && _isShown(el)) return el;
        }
        return null;
    }

    // Wrap-around index arithmetic. Covers index 0, mid, len-1 and the
    // out-of-range cases at both ends (CLAUDE.md #1199).
    function _wrapIndex(i: number, len: number) {
        if (len <= 0) return 0;
        return ((i % len) + len) % len;
    }

    // First / last element of a list.
    function _firstOf(list: any) {
        return list.length ? list[0] : null;
    }
    function _lastOf(list: any) {
        return list.length ? list[list.length - 1] : null;
    }

    // Element at wrapped index `i` of `list`.
    function _at(list: any, i: number) {
        return list[_wrapIndex(i, list.length)];
    }

    // -----------------------------------------------------------------------
    // Focus trap — modal / role="dialog"
    // -----------------------------------------------------------------------

    function _trapFocus(dialog: HTMLDialogElement, e: KeyboardEvent) {
        const focusables = _focusable(dialog);
        if (focusables.length === 0) {
            // No focusable children: trap focus on the container itself.
            e.preventDefault();
            if (dialog.getAttribute('tabindex') === null) {
                dialog.setAttribute('tabindex', '-1');
            }
            dialog.focus();
            return;
        }
        const first = _firstOf(focusables);
        const last = _lastOf(focusables);
        const active = dialog.ownerDocument.activeElement;
        if (e.shiftKey && active === first) {
            e.preventDefault();
            last.focus();
        } else if (!e.shiftKey && active === last) {
            e.preventDefault();
            first.focus();
        }
        // Mid-list Tab: let the browser advance naturally.
    }

    // Esc inside a modal — dispatch the modal's configured close event so
    // server state stays in sync (mirrors 35-dj-dialog.js reverse-sync).
    //
    // Only an EXPLICIT close control counts: the stock modal's
    // `.dj-modal__close`, or any `[dj-click]` an app marks `data-dj-close`.
    // This used to fall back to the first `[dj-click]` in the dialog, which
    // is whatever control happens to come first (a Delete or Confirm button,
    // or a Next button that needs its value) and fired it on Escape.
    let _warnedNoCloser = false;
    function _closeModal(dialog: HTMLDialogElement) {
        const closer = dialog.querySelector('.dj-modal__close[dj-click]') ||
            dialog.querySelector('[data-dj-close][dj-click]');
        if (closer) {
            // Press it, so the event carries exactly what a click on it sends
            // (its dj-value-* arguments, strict-handler binding,
            // dj-confirm, locks); a bare handleEvent(name) sent none of that.
            closer.click();
            return true;
        }
        if (!_warnedNoCloser && dialog.querySelector('[dj-click]')) {
            // Migration signal for dialogs that relied on the old fallback:
            // Escape now does nothing here instead of pressing a control that
            // might be destructive. Once per page.
            _warnedNoCloser = true;
            console.warn(
                '[djust] Escape in a role="dialog" no longer clicks its first dj-click ' +
                'control. Mark the control that closes it with data-dj-close ' +
                '(or use .dj-modal__close) to keep Escape-to-close.'
            );
        }
        return false;
    }

    // -----------------------------------------------------------------------
    // Roving — generic next/prev focus movement over a list of elements
    // -----------------------------------------------------------------------

    // Move focus among `elements` based on the pressed key. `rove` controls
    // whether tabindex is juggled (tablist) or focus is moved only
    // (accordion / dropdown menu). Returns true if the key was handled.
    function _moveFocus(elements: any, current: HTMLElement, key: string, forwardKeys: string[], backKeys: string[], rove: any) {
        if (elements.length === 0) return false;
        const idx = elements.indexOf(current);
        let target = null;
        if (forwardKeys.indexOf(key) !== -1) {
            target = _at(elements, (idx < 0 ? -1 : idx) + 1);
        } else if (backKeys.indexOf(key) !== -1) {
            target = _at(elements, (idx < 0 ? 0 : idx) - 1);
        } else if (key === 'Home') {
            target = _firstOf(elements);
        } else if (key === 'End') {
            target = _lastOf(elements);
        }
        if (!target) return false;
        if (rove) {
            // Exactly one element in the tab order at a time.
            elements.forEach(function (el: HTMLElement) {
                el.setAttribute('tabindex', el === target ? '0' : '-1');
            });
        }
        target.focus();
        return target;
    }

    // -----------------------------------------------------------------------
    // Per-pattern handlers
    // -----------------------------------------------------------------------

    const autoTablistSelector = '[role="tablist"][data-dj-tab-activation="auto"]';

    function _tabsOf(tablist: HTMLElement) {
        return Array.from(tablist.querySelectorAll('[role="tab"]')).filter(
            (tab) => tab.closest('[role="tablist"]') === tablist
        );
    }

    function _handleTablist(tablist: HTMLElement, target: any, e: KeyboardEvent) {
        const tabs = _tabsOf(tablist);
        const current = target.closest('[role="tab"]');
        if (!current) return false;
        const automatic = tablist.matches(autoTablistSelector);
        const enabled = automatic ? tabs.filter((tab) => !tab.matches(':disabled,[aria-disabled="true"]')) : tabs;
        const next = _moveFocus(enabled, current, e.key,
            ['ArrowRight', 'ArrowDown'], ['ArrowLeft', 'ArrowUp'], true);
        if (next) {
            e.preventDefault();
            if (automatic && next !== current) next.click();
            return true;
        }
        return false;
    }

    // WAI-ARIA tabs: focus entering a tab list lands on the SELECTED tab.
    // The arrow keys move the Tab stop to the tab they focus; once focus
    // leaves the list, give the stop back to the selected tab, so Tab and
    // Shift+Tab into the list find it again. A list with no selected tab keeps
    // whatever stop it has.
    function _onTablistFocusOut(e: FocusEvent) {
        const tab = e.target && (e.target as HTMLElement).closest && (e.target as HTMLElement).closest('[role="tab"]');
        if (!tab) return;
        const tablist = tab.closest('[role="tablist"]');
        if (!tablist) return;
        const next = e.relatedTarget;
        if (next && tablist.contains(next as Node)) return;
        _syncTabStops(tablist);
    }

    function _syncTabStops(tablist: HTMLElement) {
        const tabs = _tabsOf(tablist);
        const selected = tabs.find(function (el) {
            return el.getAttribute('aria-selected') === 'true';
        });
        if (!selected) return;
        tabs.forEach(function (el) {
            const stop = el === selected ? '0' : '-1';
            if (el.getAttribute('tabindex') !== stop) el.setAttribute('tabindex', stop);
        });
    }

    function _handleAccordion(accordion: HTMLElement, target: any, e: KeyboardEvent) {
        const triggers = Array.prototype.slice.call(
            accordion.querySelectorAll('.dj-accordion__trigger')
        );
        const current = target.closest('.dj-accordion__trigger');
        if (!current) return false;
        // Focus-movement only — accordion headers keep their native tab
        // order (no tabindex juggling, per W3C APG).
        if (_moveFocus(triggers, current, e.key,
            ['ArrowDown'], ['ArrowUp'], false)) {
            e.preventDefault();
            return true;
        }
        return false;
    }

    // True when a dropdown is in its open state. The dropdown templatetag
    // emits a bare `data-open` attribute when open
    // (djust_components.py:368/386); `hasAttribute` also matches the
    // `data-open="true"` form used by other component variants.
    function _dropdownOpen(dropdown: HTMLElement) {
        return !!dropdown && dropdown.hasAttribute('data-open');
    }

    const _DROPDOWN_SELECTOR = '.dj-dropdown, .dj-dropdown-menu';
    const _MENUITEM_SELECTOR =
        '[role="menuitem"], [role="menuitemradio"], [role="menuitemcheckbox"], ' +
        'a[href], button:not([disabled])';
    const _CURRENT_ITEM_SELECTOR =
        '[role="menuitem"], [role="menuitemradio"], [role="menuitemcheckbox"], a[href], button';

    // Type-ahead: a printable key moves to the next item whose label starts
    // with it, wrapping, starting after the current item.
    function _typeAhead(menuitems: HTMLElement[], current: HTMLElement, key: string) {
        if (key.length !== 1 || !/\S/.test(key)) return null;
        const ch = key.toLowerCase();
        const start = menuitems.indexOf(current);
        for (let step = 1; step <= menuitems.length; step++) {
            const item = _at(menuitems, start + step);
            if ((item.textContent || '').trim().toLowerCase().indexOf(ch) === 0) return item;
        }
        return null;
    }

    function _handleDropdown(dropdown: HTMLElement, target: any, e: KeyboardEvent) {
        const menu = dropdown.querySelector('[role="menu"]');
        const trigger = dropdown.querySelector('.dj-dropdown__trigger, .dj-dropdown-menu__trigger');
        if (e.key === 'Escape') {
            e.preventDefault();
            _dispatchFrom(trigger!);
            if (trigger) trigger.focus();
            return true;
        }
        if (!menu) return false;
        const menuitems = Array.prototype.slice.call(
            menu.querySelectorAll(_MENUITEM_SELECTOR)
        ).filter(function (item) {
            return item.getAttribute('aria-disabled') !== 'true';
        });
        if (menuitems.length === 0) return false;
        // First Arrow/Home/End from the trigger focuses an item.
        const current = target.closest(_CURRENT_ITEM_SELECTOR);
        if (!current || menuitems.indexOf(current) === -1) {
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp' ||
                e.key === 'Home' || e.key === 'End') {
                e.preventDefault();
                const wantLast = e.key === 'ArrowUp' || e.key === 'End';
                const item = wantLast ? _lastOf(menuitems) : _firstOf(menuitems);
                item.focus();
                return true;
            }
            return false;
        }
        if (_moveFocus(menuitems, current, e.key,
            ['ArrowDown'], ['ArrowUp'], false)) {
            e.preventDefault();
            return true;
        }
        if (!e.ctrlKey && !e.metaKey && !e.altKey) {
            const match = _typeAhead(menuitems, current, e.key);
            if (match) {
                e.preventDefault();
                match.focus();
                return true;
            }
        }
        return false;
    }

    // -----------------------------------------------------------------------
    // Delegated keydown dispatcher
    // -----------------------------------------------------------------------

    function _handleKeydown(e: KeyboardEvent) {
        const target = e.target;
        if (!target || typeof (target as HTMLElement).closest !== 'function') return;

        // 1. Modal / dialog — most specific. Focus trap + Esc-to-close.
        const dialog = (target as HTMLElement).closest('[role="dialog"], .dj-modal');
        if (dialog && _isDialog(dialog)) {
            // With nested dialogs the trap always acts on the TOP open dialog.
            const top = _topDialog(target) || dialog;
            // A dropdown nested INSIDE this dialog still needs arrow roving
            // and Esc-to-close (#1533). `closest` matches a dropdown that is
            // a descendant of the dialog; `dialog.contains` makes the intent
            // explicit (and guards a dropdown outside the dialog subtree).
            const innerDropdown = (target as HTMLElement).closest(_DROPDOWN_SELECTOR);
            const dropdownInDialog =
                innerDropdown && dialog.contains(innerDropdown);
            // A handler closer to the target already took Tab or Escape (a
            // hook that runs its own dialog handling calls preventDefault):
            // do not act on it a second time. Only these two keys: the roving
            // below (and the dropdown, tablist and accordion handlers) keep
            // running after an earlier preventDefault, as before.
            if ((e.key === 'Tab' || e.key === 'Escape') && e.defaultPrevented) return;
            // Tab is handled FIRST and returned — the focus trap is always
            // dialog-scoped and must never fall through to the dropdown.
            if (e.key === 'Tab') {
                _trapFocus(top, e);
                return;
            }
            if (e.key === 'Escape') {
                // An open inner dropdown consumes Esc first (close the
                // dropdown, refocus its trigger); a closed/absent dropdown
                // lets Esc close the dialog as before.
                if (dropdownInDialog && _dropdownOpen(innerDropdown)) {
                    e.preventDefault();
                    _handleDropdown(innerDropdown, target, e);
                    return;
                }
                // A native modal closes itself (cancel → close); its close
                // event reaches the server through dj-dialog-close-event.
                if (_isNativeModal(top)) return;
                e.preventDefault();
                _closeModal(top);
                return;
            }
            // Arrow / Home / End — route to a nested dropdown if present.
            if (dropdownInDialog &&
                _handleDropdown(innerDropdown, target, e)) {
                return;
            }
            // The dialog still swallows non-dropdown arrow keys (unchanged).
            return;
        }

        // 2. Dropdown — Arrow roving + Esc.
        const dropdown = (target as HTMLElement).closest(_DROPDOWN_SELECTOR);
        if (dropdown && _handleDropdown(dropdown, target, e)) return;

        // 3. Tablist — Arrow roving.
        const tablist = (target as HTMLElement).closest('[role="tablist"]');
        if (tablist && _handleTablist(tablist, target, e)) return;

        // 4. Accordion — Arrow focus movement.
        const accordion = (target as HTMLElement).closest('.dj-accordion');
        if (accordion && _handleAccordion(accordion, target, e)) return;
    }

    // -----------------------------------------------------------------------
    // Modal presence observer — focus-in on open, focus-restore on close
    // -----------------------------------------------------------------------

    function _onDialogAdded(dialog: HTMLDialogElement) {
        const tracked = _dialogStack.some(function (entry) {
            return entry.el === dialog;
        });
        if (tracked) return;
        const doc = dialog.ownerDocument;
        let returnFocus = doc.activeElement;
        if (returnFocus && dialog.contains(returnFocus)) returnFocus = _lastOutsideFocus;
        _dialogStack.push({ el: dialog, returnFocus: returnFocus });
        const focusables = _focusable(dialog);
        if (focusables.length > 0) {
            _firstOf(focusables).focus();
        } else {
            if (dialog.getAttribute('tabindex') === null) {
                dialog.setAttribute('tabindex', '-1');
            }
            dialog.focus();
        }
    }

    function _onDialogRemoved(dialog: HTMLDialogElement) {
        let idx = -1;
        for (let i = _dialogStack.length - 1; i >= 0; i--) {
            // eslint-disable-next-line security/detect-object-injection
            if (_dialogStack[i].el === dialog) {
                idx = i;
                break;
            }
        }
        if (idx < 0) return;
        const entry = _dialogStack.splice(idx, 1)[0];
        if (entry.returnFocus &&
            typeof entry.returnFocus.focus === 'function' &&
            entry.returnFocus.isConnected) {
            entry.returnFocus.focus();
        } else if (document.body &&
                   typeof document.body.focus === 'function') {
            // The recorded return target was removed from the DOM while
            // the dialog was open (e.g. a morphdom patch replaced the
            // opener's region). Focusing a detached node is a silent
            // no-op, which would strand keyboard focus; fall back to the
            // document body so focus lands somewhere reachable (#1532).
            document.body.focus();
        }
    }

    function _scanForDialogs(node: HTMLElement, onFound: (...args: any[]) => void) {
        if (node.nodeType !== 1) return;
        if (_isDialog(node)) onFound(node);
        if (typeof node.querySelectorAll === 'function') {
            const nested = node.querySelectorAll('[role="dialog"], .dj-modal');
            nested.forEach(function (n) {
                if (_isDialog(n)) onFound(n);
            });
        }
    }

    function _installObserver() {
        const doc = document;
        // Initial pass — dialogs present at page load.
        const initial = doc.querySelectorAll('[role="dialog"], .dj-modal');
        initial.forEach(function (el) {
            if (_isDialog(el)) _onDialogAdded(el as HTMLDialogElement);
        });
        doc.querySelectorAll(autoTablistSelector).forEach(_syncTabStops);

        const observer = new MutationObserver(function (mutations) {
            const tablists = new Set();
            mutations.forEach(function (m) {
                const list = (m.target as HTMLElement).closest?.('[role="tablist"]');
                if (list?.matches(autoTablistSelector)) tablists.add(list);
                if (m.type !== 'childList') return;
                m.addedNodes.forEach(function (n) {
                    _scanForDialogs(n as HTMLElement, _onDialogAdded);
                    if ((n as HTMLElement).matches?.(autoTablistSelector)) tablists.add(n);
                    (n as HTMLElement).querySelectorAll?.(autoTablistSelector).forEach((el: HTMLElement) => tablists.add(el));
                });
                m.removedNodes.forEach(function (n) {
                    _scanForDialogs(n as HTMLElement, _onDialogRemoved);
                });
            });
            tablists.forEach(_syncTabStops as (list: any) => void);
        });
        observer.observe(doc.documentElement, {
            childList: true,
            subtree: true,
            attributeFilter: ['aria-selected', 'tabindex', 'data-dj-tab-activation'],
        });
    }

    function _init() {
        document.addEventListener('keydown', _handleKeydown, false);
        document.addEventListener('focusout', _onTablistFocusOut, false);
        document.addEventListener('focusin', function (e) {
            const el = e.target;
            if (el && (el as HTMLElement).closest && !(el as HTMLElement).closest('[role="dialog"], .dj-modal')) {
                _lastOutsideFocus = el as HTMLElement;
            }
        }, true);
        _installObserver();
    }

    if (typeof document !== 'undefined') {
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', _init);
        } else {
            _init();
        }
    }

    // Small test surface (mirrors 35-dj-dialog.js).
    globalThis.djust = globalThis.djust || {};
    globalThis.djust.keyboardNav = {
        _handleKeydown: _handleKeydown,
        _onTablistFocusOut: _onTablistFocusOut,
        _focusable: _focusable,
        _wrapIndex: _wrapIndex,
        _dialogStack: _dialogStack,
    };
})();
