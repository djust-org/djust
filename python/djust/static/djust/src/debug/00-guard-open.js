/**
 * djust Developer Bar
 * Professional debugging tools for djust applications
 */

(function() {
    'use strict';

    // Check if we should load the debug panel
    if (!window.DEBUG_MODE) {
        if (globalThis.djustDebug) {
            console.log('[djust] Debug panel disabled (DEBUG_MODE=false)');
        }
        return;
    }
