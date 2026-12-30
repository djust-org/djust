// ============================================================================
// Flash Messages — Server-to-client transient notifications (put_flash)
// ============================================================================

import type { DjustFlashLevel, DjustFlashPayload } from './types.ts';

(function () {

    const CONTAINER_ID = 'dj-flash-container';
    const DEFAULT_AUTO_DISMISS = 5000;
    const REMOVE_TRANSITION_MS = 300;

    /**
     * Get or create the flash container element.
     * Returns null if the container doesn't exist in the DOM (tag not used).
     */
    function getContainer(): HTMLElement | null {
        return document.getElementById(CONTAINER_ID);
    }

    /**
     * Handle a flash message from the server.
     *
     * data.action === 'put':   render a new flash message
     * data.action === 'clear': remove existing messages (optionally by level)
     */
    function handleFlash(data: DjustFlashPayload): void {
        if (globalThis.djustDebug) console.log('[LiveView] flash: %o', data);

        if (data.action === 'clear') {
            clearFlash(data.level);
            return;
        }

        if (data.action === 'put') {
            showFlash(data.level, data.message);
        }
    }

    /**
     * Render a flash message into the container.
     */
    function showFlash(level: DjustFlashLevel, message: string): void {
        const container = getContainer();
        if (!container) {
            if (globalThis.djustDebug) console.log('[LiveView] flash: no #dj-flash-container found, skipping');
            return;
        }

        const el = document.createElement('div');
        el.className = 'dj-flash dj-flash-' + level;
        // One live region per message, its politeness by level. The container is not a live
        // region: an alert inside a status region leaves the announcement to each screen reader.
        el.setAttribute('role', level === 'warning' || level === 'error' ? 'alert' : 'status');
        el.setAttribute('data-dj-flash-level', level);
        el.textContent = message;

        container.appendChild(el);

        // Auto-dismiss
        let timeout = parseInt(container.getAttribute('data-dj-auto-dismiss') ?? '', 10);
        if (isNaN(timeout)) {
            timeout = DEFAULT_AUTO_DISMISS;
        }
        if (timeout > 0) {
            setTimeout(function () {
                dismissFlash(el);
            }, timeout);
        }
    }

    /**
     * Dismiss a single flash element with a removal animation.
     */
    function dismissFlash(el: Element | null): void {
        if (!el || !el.parentNode) return;
        el.classList.add('dj-flash-removing');
        setTimeout(function () {
            if (el.parentNode) {
                el.parentNode.removeChild(el);
            }
        }, REMOVE_TRANSITION_MS);
    }

    /**
     * Clear flash messages from the container.
     * If level is provided, only clear messages with that level.
     */
    function clearFlash(level?: DjustFlashLevel): void {
        const container = getContainer();
        if (!container) return;

        const selector = level
            ? '.dj-flash[data-dj-flash-level="' + level + '"]'
            : '.dj-flash';
        const elements = container.querySelectorAll(selector);
        elements.forEach(function (el) {
            dismissFlash(el);
        });
    }

    // Expose to djust namespace
    window.djust.flash = {
        handleFlash: handleFlash,
        show: showFlash,
        clear: clearFlash,
        dismiss: dismissFlash,
    };

})();
