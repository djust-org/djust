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

    // The panel's class. This file holds its state and start-up; each module
    // after it adds the methods of one part with extendPanel().
    /** Each module adds methods to the panel, so its members are open-ended. */
    


    class DjustDebugPanel {
        constructor(config = {}) {
            this.config = {
                enabled: true,
                position: 'bottom',
                theme: 'dark',
                maxHistory: 100,
                maxPatchHistory: 50,
                shortcuts: {
                    toggle: navigator.platform.match(/Mac/) ? 'Cmd+Shift+D' : 'Ctrl+Shift+D',
                    search: navigator.platform.match(/Mac/) ? 'Cmd+Shift+F' : 'Ctrl+Shift+F',
                    clear: navigator.platform.match(/Mac/) ? 'Cmd+Shift+C' : 'Ctrl+Shift+C',
                },
                ...config
            };

            this.state = {
                isOpen: false,
                activeTab: 'events',
                searchQuery: '',
                // Dockable panel (fixes the full-width bottom dock covering
                // bottom-anchored app UI, e.g. a chat input)
                dock: ['bottom', 'left', 'right'].includes(this.config.position)
                    ? this.config.position
                    : 'bottom',
                panelHeight: 400,
                panelWidth: 480,
                filters: {
                    types: [],
                    severity: 'all',
                    eventName: '',
                    eventStatus: 'all',
                    timingTransport: 'all',
                    timingFlaggedOnly: false
                }
            };

            this.tabs = new Map();
            this.eventHistory = [];
            this.turnHistory = [];
            this.maxTurnHistory = this.config.maxHistory || 100;
            this._seenTurnIds = new Set();
            this.patchHistory = [];
            this.networkHistory = [];
            this.stateHistory = [];  // State timeline tracking
            this.maxStateHistory = 50;  // Maximum state snapshots to keep
            this.errorCount = 0;
            this.warningCount = 0;

            // Performance metrics tracking
            this.memoryHistory = [];  // Array of {timestamp, memory_mb, context_bytes}
            this.maxMemoryHistoryLength = 50;
            this.totalContextSize = 0;
            this.contextSizeCount = 0;

            // Real data from server
            this.handlers = null;
            this.components = null;
            this.variables = null;
            this.performance = null;
            this.viewInfo = null;

            this.init();
        }

        init() {
            this.createFloatingButton();
            this.createPanel();
            this.registerTabs();
            this.attachEventListeners();
            this._initDockUI();
            this.hookIntoLiveView();
            this.loadState();

            // Intercept console.warn for [LiveView] messages
            if (typeof this._initWarningInterceptor === 'function') {
                this._initWarningInterceptor();
            }

            // Initialize latency simulator
            if (typeof this._initLatencySim === 'function') {
                this._initLatencySim();
            }

            if (globalThis.djustDebug) {
                console.log('[djust] Developer Bar initialized 🐍');
            }
        }
    }

    // Copy a module's methods onto the panel. `part` extends the panel only so
    // that TypeScript types `this` in its methods; it is never instantiated.
    function extendPanel(part) {
        for (const name of Object.getOwnPropertyNames(part.prototype)) {
            if (name === 'constructor') continue;
            Object.defineProperty(DjustDebugPanel.prototype, name,
                Object.getOwnPropertyDescriptor(part.prototype, name));
        }
    }



    extendPanel(class extends DjustDebugPanel {
        createFloatingButton() {
            // Check if button already exists
            const existingButton = document.getElementById('djust-debug-button');
            if (existingButton) {
                existingButton.remove();
            }

            this.button = document.createElement('button');
            this.button.id = 'djust-debug-button';
            this.button.className = 'djust-debug-button';
            this.button.setAttribute('aria-label', 'djust Developer Tools');
            this.button.setAttribute('title', `djust Developer Tools (${this.config.shortcuts.toggle})`);

            // Use the djust icon
            this.button.innerHTML = `
                <img src="/static/images/djust-icon.png" alt="djust" class="djust-logo">
                <span class="error-badge" style="display: none;">0</span>
            `;

            // Check if styles already exist
            const existingStyle = document.getElementById('djust-debug-button-styles');
            if (!existingStyle) {
                // Add styles only if they don't exist
                const style = document.createElement('style');
                style.id = 'djust-debug-button-styles';
                style.textContent = `
                .djust-debug-button {
                    position: fixed;
                    bottom: 20px;
                    right: 20px;
                    width: 50px;
                    height: 50px;
                    padding: 0;
                    background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
                    border: 2px solid rgba(229, 115, 36, 0.3);
                    border-radius: 50%;
                    cursor: pointer;
                    z-index: 10000;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
                    transition: all 0.3s ease;
                }

                .djust-debug-button:hover {
                    transform: scale(1.1);
                    border-color: rgba(229, 115, 36, 0.6);
                    box-shadow: 0 6px 20px rgba(229, 115, 36, 0.3);
                }

                .djust-debug-button.active {
                    animation: activity-pulse 0.5s ease;
                }

                .djust-debug-button .djust-logo {
                    width: 30px;
                    height: 30px;
                    object-fit: contain;
                    filter: brightness(1.1);
                    transition: transform 0.3s ease;
                }

                .djust-debug-button:hover .djust-logo {
                    transform: rotate(10deg) scale(1.1);
                }

                .djust-debug-button .error-badge {
                    position: absolute;
                    top: -5px;
                    right: -5px;
                    background: #ef4444;
                    color: white;
                    font-size: 10px;
                    font-weight: bold;
                    padding: 2px 6px;
                    border-radius: 10px;
                    min-width: 18px;
                    text-align: center;
                    box-shadow: 0 2px 4px rgba(0, 0, 0, 0.2);
                }

                @keyframes activity-pulse {
                    0% { transform: scale(1); }
                    50% { transform: scale(1.15); }
                    100% { transform: scale(1); }
                }

                .djust-debug-button.error {
                    animation: error-shake 0.5s ease;
                    border-color: #ef4444;
                }

                @keyframes error-shake {
                    0%, 100% { transform: translateX(0); }
                    25% { transform: translateX(-5px); }
                    75% { transform: translateX(5px); }
                }
            `;

                document.head.appendChild(style);
            }

            document.body.appendChild(this.button);

            // Button click handler
            this.button.addEventListener('click', () => this.toggle());
        }

        createPanel() {
            // Check if panel already exists
            const existingPanel = document.getElementById('djust-debug-panel');
            if (existingPanel) {
                existingPanel.remove();
            }

            this.panel = document.createElement('div');
            this.panel.id = 'djust-debug-panel';
            this.panel.className = 'djust-debug-panel';
            // Don't set display:none inline, let CSS handle it

            this.panel.innerHTML = `
                <div class="djust-panel-header">
                    <div class="djust-panel-title">
                        <img src="/static/images/djust-icon.png" alt="djust" class="djust-panel-logo">
                        <span>djust Developer Tools</span>
                        <span class="djust-version">v0.5.0</span>
                    </div>
                    <div class="djust-panel-controls">
                        <input type="text" class="djust-search" placeholder="Search...">
                        <button class="djust-btn-export" title="Export Session">
                            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
                                <path d="M8 11V3M8 3L5 6M8 3L11 6M3 13H13" stroke-linecap="round" stroke-linejoin="round"/>
                            </svg>
                        </button>
                        <button class="djust-btn-import" title="Import Session">
                            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
                                <path d="M8 3V11M8 11L5 8M8 11L11 8M3 13H13" stroke-linecap="round" stroke-linejoin="round"/>
                            </svg>
                        </button>
                        <button class="djust-btn-clear" title="Clear All">
                            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
                                <path d="M5 2V1H11V2M2 2H14M3 2V14H13V2M6 5V11M10 5V11" stroke-linecap="round" stroke-linejoin="round"/>
                            </svg>
                        </button>
                        <div class="djust-dock-controls" role="group" aria-label="Dock position">
                            <button class="djust-btn-dock" data-dock="left" title="Dock to left">
                                <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
                                    <rect x="1.5" y="2.5" width="13" height="11" rx="1"/>
                                    <rect x="1.5" y="2.5" width="5" height="11" rx="1" fill="currentColor" stroke="none"/>
                                </svg>
                            </button>
                            <button class="djust-btn-dock" data-dock="bottom" title="Dock to bottom">
                                <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
                                    <rect x="1.5" y="2.5" width="13" height="11" rx="1"/>
                                    <rect x="1.5" y="8.5" width="13" height="5" rx="1" fill="currentColor" stroke="none"/>
                                </svg>
                            </button>
                            <button class="djust-btn-dock" data-dock="right" title="Dock to right">
                                <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
                                    <rect x="1.5" y="2.5" width="13" height="11" rx="1"/>
                                    <rect x="9.5" y="2.5" width="5" height="11" rx="1" fill="currentColor" stroke="none"/>
                                </svg>
                            </button>
                        </div>
                        <button class="djust-btn-settings" title="Settings">
                            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
                                <circle cx="8" cy="8" r="2"/>
                                <path d="M8 1V3M8 13V15M1 8H3M13 8H15M2.5 2.5L4 4M12 12L13.5 13.5M2.5 13.5L4 12M12 4L13.5 2.5"/>
                            </svg>
                        </button>
                        <button class="djust-btn-close" title="Close">
                            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2">
                                <path d="M4 4L12 12M4 12L12 4" stroke-linecap="round"/>
                            </svg>
                        </button>
                    </div>
                </div>
                <div class="djust-panel-body">
                    <div class="djust-panel-sidebar">
                        <div class="djust-tabs"></div>
                    </div>
                    <div class="djust-panel-content">
                        <div class="djust-tab-content"></div>
                    </div>
                </div>
                <div class="djust-panel-footer">
                    <div class="djust-status">
                        <span class="djust-status-indicator"></span>
                        <span class="djust-status-text">Connected</span>
                    </div>
                    <div class="djust-stats">
                        <span class="djust-stat">Events: <span id="event-count">0</span></span>
                        <span class="djust-stat">Patches: <span id="patch-count">0</span></span>
                        <span class="djust-stat">Errors: <span id="error-count">0</span></span>
                        <span class="djust-stat warnings-stat">Warnings: <span id="warning-count">0</span></span>
                    </div>
                </div>
            `;

            // Add panel styles
            const panelStyle = document.createElement('style');
            panelStyle.id = 'djust-debug-panel-styles';
            panelStyle.textContent = `
                .djust-debug-panel {
                    position: fixed !important;
                    bottom: 0px !important;
                    left: 0px !important;
                    right: 0px !important;
                    width: 100% !important;
                    height: 400px !important;
                    background: #0f172a !important;
                    border-top: 2px solid #E57324 !important;
                    color: #f1f5f9 !important;
                    font-family: 'JetBrains Mono', 'Monaco', 'Courier New', monospace;
                    font-size: 13px;
                    z-index: 999999 !important;
                    display: none; /* Initially hidden */
                    flex-direction: column;
                    box-shadow: 0 -4px 12px rgba(0, 0, 0, 0.5);
                    transform: translateZ(0); /* Force GPU acceleration */
                    -webkit-transform: translateZ(0);
                }

                .djust-panel-header {
                    display: flex !important;
                    justify-content: space-between;
                    align-items: center;
                    padding: 10px 15px;
                    background: #1e293b !important;
                    border-bottom: 1px solid #334155;
                    min-height: 40px;
                }

                .djust-panel-title {
                    display: flex;
                    align-items: center;
                    gap: 10px;
                }

                .djust-panel-logo {
                    width: 24px;
                    height: 24px;
                    object-fit: contain;
                }

                .djust-version {
                    font-size: 11px;
                    color: #64748b;
                    margin-left: 5px;
                }

                .djust-panel-controls {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }

                .djust-search {
                    padding: 6px 12px;
                    background: rgba(15, 23, 42, 0.6);
                    border: 1px solid rgba(148, 163, 184, 0.2);
                    border-radius: 6px;
                    color: #f1f5f9;
                    width: 200px;
                    font-size: 13px;
                    transition: all 0.2s ease;
                }

                .djust-search:focus {
                    outline: none;
                    border-color: #E57324;
                    background: rgba(15, 23, 42, 0.8);
                    box-shadow: 0 0 0 2px rgba(229, 115, 36, 0.2);
                }

                .djust-search::placeholder {
                    color: #64748b;
                }

                .djust-panel-controls button {
                    background: transparent;
                    border: 1px solid transparent;
                    cursor: pointer;
                    padding: 6px;
                    border-radius: 6px;
                    color: #94a3b8;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    transition: all 0.15s ease;
                    width: 32px;
                    height: 32px;
                }

                .djust-panel-controls button:hover {
                    background: rgba(148, 163, 184, 0.1);
                    border-color: rgba(148, 163, 184, 0.2);
                    color: #f1f5f9;
                }

                .djust-panel-controls button:active {
                    background: rgba(148, 163, 184, 0.15);
                    transform: scale(0.95);
                }

                .djust-dock-controls {
                    display: flex;
                    align-items: center;
                    gap: 2px;
                    padding: 0 4px;
                    border-left: 1px solid rgba(148, 163, 184, 0.2);
                    border-right: 1px solid rgba(148, 163, 184, 0.2);
                }

                .djust-panel-controls button.djust-btn-dock.active {
                    color: #E57324;
                    background: rgba(229, 115, 36, 0.1);
                    border-color: rgba(229, 115, 36, 0.3);
                }

                .djust-resize-handle {
                    position: absolute;
                    z-index: 10;
                    background: transparent;
                    transition: background 0.15s ease;
                }

                .djust-resize-handle:hover,
                .djust-resize-handle.dragging {
                    background: rgba(229, 115, 36, 0.5);
                }

                .djust-resize-handle.djust-resize-ns {
                    top: 0;
                    left: 0;
                    right: 0;
                    height: 6px;
                    cursor: ns-resize;
                }

                .djust-resize-handle.djust-resize-ew-left {
                    left: 0;
                    top: 0;
                    bottom: 0;
                    width: 6px;
                    cursor: ew-resize;
                }

                .djust-resize-handle.djust-resize-ew-right {
                    right: 0;
                    top: 0;
                    bottom: 0;
                    width: 6px;
                    cursor: ew-resize;
                }

                .djust-panel-controls button.djust-btn-close:hover {
                    background: rgba(239, 68, 68, 0.1);
                    border-color: rgba(239, 68, 68, 0.3);
                    color: #ef4444;
                }

                .djust-panel-controls button svg {
                    width: 16px;
                    height: 16px;
                }

                .djust-panel-body {
                    display: flex !important;
                    flex: 1;
                    overflow: hidden;
                    background: #0f172a !important;
                    color: white !important;
                }

                .djust-panel-sidebar {
                    width: 200px;
                    background: #1e293b;
                    border-right: 1px solid #334155;
                    overflow-y: auto;
                }

                .djust-tabs {
                    padding: 10px;
                    display: flex;
                    flex-direction: column;
                    gap: 2px;
                }

                .djust-tab {
                    display: flex;
                    align-items: center;
                    gap: 10px;
                    padding: 10px 12px;
                    cursor: pointer;
                    transition: all 0.2s ease;
                    border-radius: 6px;
                    position: relative;
                    color: #94a3b8;
                    font-size: 13px;
                    font-weight: 500;
                }

                .djust-tab:hover {
                    background: rgba(148, 163, 184, 0.08);
                    color: #f1f5f9;
                }

                .djust-tab.active {
                    background: rgba(229, 115, 36, 0.1);
                    color: #E57324;
                }

                .djust-tab.active::before {
                    content: '';
                    position: absolute;
                    left: 0;
                    top: 50%;
                    transform: translateY(-50%);
                    width: 3px;
                    height: 20px;
                    background: #E57324;
                    border-radius: 0 3px 3px 0;
                }

                .djust-tab-icon {
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    width: 16px;
                    height: 16px;
                }

                .djust-tab-icon svg {
                    width: 16px;
                    height: 16px;
                }

                .djust-tab-name {
                    flex: 1;
                }

                .djust-panel-content {
                    flex: 1;
                    overflow: auto;
                    padding: 15px;
                }

                .djust-panel-footer {
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                    padding: 8px 15px;
                    background: rgba(30, 41, 59, 0.5);
                    border-top: 1px solid rgba(51, 65, 85, 0.5);
                    font-size: 11px;
                    backdrop-filter: blur(10px);
                }

                .djust-status {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }

                .djust-status-indicator {
                    width: 8px;
                    height: 8px;
                    background: #10b981;
                    border-radius: 50%;
                    box-shadow: 0 0 0 2px rgba(16, 185, 129, 0.2);
                    animation: pulse 2s infinite;
                }

                @keyframes pulse {
                    0%, 100% {
                        opacity: 1;
                        box-shadow: 0 0 0 2px rgba(16, 185, 129, 0.2);
                    }
                    50% {
                        opacity: 0.6;
                        box-shadow: 0 0 0 4px rgba(16, 185, 129, 0.1);
                    }
                }

                .djust-stats {
                    display: flex;
                    gap: 16px;
                    color: #64748b;
                    font-weight: 500;
                }

                .djust-stat span:last-child {
                    color: #f1f5f9;
                    font-weight: 600;
                    margin-left: 4px;
                }

                .djust-stat.warnings-stat {
                    color: #fb923c;
                }

                .djust-stat.warnings-stat span {
                    color: #fdba74;
                }

                /* Compact item styles */
                .event-item, .network-item, .patch-item {
                    border: 1px solid rgba(51, 65, 85, 0.3);
                    border-radius: 4px;
                    margin-bottom: 4px;
                    background: rgba(30, 41, 59, 0.3);
                    transition: all 0.15s ease;
                }

                .event-item:hover, .network-item:hover, .patch-item:hover {
                    background: rgba(30, 41, 59, 0.5);
                    border-color: rgba(229, 115, 36, 0.3);
                }

                .event-item.error {
                    border-color: rgba(239, 68, 68, 0.5);
                    background: rgba(127, 29, 29, 0.2);
                }

                /* Expandable headers */
                .event-header, .network-header, .patch-header {
                    padding: 8px 12px;
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    cursor: default;
                    font-size: 12px;
                    color: #e2e8f0;
                }

                .expandable .event-header,
                .expandable .network-header,
                .expandable .patch-header {
                    cursor: pointer;
                }

                .expand-icon {
                    width: 12px;
                    display: inline-block;
                    transition: transform 0.15s ease;
                    color: #94a3b8;
                }

                .expanded .expand-icon {
                    transform: rotate(90deg);
                }

                /* Compact info spans */
                .event-name, .patch-count, .network-type {
                    font-weight: 600;
                    color: #f1f5f9;
                }

                .event-duration, .patch-duration, .network-size {
                    padding: 2px 6px;
                    background: rgba(59, 130, 246, 0.2);
                    border-radius: 3px;
                    font-size: 11px;
                    color: #93c5fd;
                }

                .timing-badge {
                    padding: 2px 6px;
                    border-radius: 3px;
                    font-size: 11px;
                    font-family: 'SF Mono', Monaco, monospace;
                    margin-left: 6px;
                    display: inline-block;
                }

                .timing-badge.server-handler {
                    background: rgba(168, 85, 247, 0.2);
                    color: #c084fc;
                }

                .timing-badge.server-render {
                    background: rgba(236, 72, 153, 0.2);
                    color: #f9a8d4;
                }

                .timing-badge.server-total {
                    background: rgba(34, 197, 94, 0.2);
                    color: #86efac;
                }

                .timing-badge.client-apply {
                    background: rgba(59, 130, 246, 0.2);
                    color: #93c5fd;
                }

                .timing-badge.round-trip {
                    background: rgba(251, 146, 60, 0.2);
                    color: #fdba74;
                    font-weight: 600;
                }

                .event-param-count {
                    padding: 2px 6px;
                    background: rgba(148, 163, 184, 0.15);
                    border-radius: 3px;
                    font-size: 11px;
                    color: #94a3b8;
                }

                .element-badge {
                    padding: 2px 8px;
                    background: rgba(245, 158, 11, 0.2);
                    border: 1px solid rgba(245, 158, 11, 0.3);
                    border-radius: 3px;
                    font-size: 11px;
                    color: #fbbf24;
                    font-family: 'SF Mono', Monaco, monospace;
                    margin-left: 8px;
                }

                .element-info {
                    padding: 8px 12px;
                    background: rgba(30, 41, 59, 0.5);
                    border-radius: 4px;
                    font-family: 'SF Mono', Monaco, monospace;
                    font-size: 11px;
                    color: #cbd5e1;
                    line-height: 1.6;
                }

                .element-info div {
                    margin: 2px 0;
                }

                .element-info strong {
                    color: #fbbf24;
                }

                .event-time, .patch-time, .network-time {
                    margin-left: auto;
                    font-size: 11px;
                    color: #64748b;
                }

                .network-direction {
                    width: 16px;
                    text-align: center;
                    font-weight: bold;
                }

                .network-direction:contains('↑') { color: #10b981; }
                .network-direction:contains('↓') { color: #3b82f6; }

                .network-debug {
                    font-size: 14px;
                }

                .patch-types {
                    font-size: 11px;
                    color: #94a3b8;
                }

                /* Expanded details */
                .event-details, .network-details, .patch-details {
                    padding: 12px;
                    border-top: 1px solid rgba(51, 65, 85, 0.3);
                    background: rgba(15, 23, 42, 0.3);
                    max-height: 400px;
                    overflow-y: auto;
                }

                .event-section {
                    margin-bottom: 12px;
                }

                .event-section:last-child {
                    margin-bottom: 0;
                }

                .event-section-title {
                    font-size: 11px;
                    font-weight: 600;
                    color: #94a3b8;
                    text-transform: uppercase;
                    margin-bottom: 6px;
                    letter-spacing: 0.05em;
                }

                .event-section pre,
                .network-payload pre,
                .patch-value pre {
                    margin: 0;
                    padding: 8px;
                    background: rgba(0, 0, 0, 0.3);
                    border-radius: 4px;
                    font-size: 11px;
                    color: #e2e8f0;
                    overflow-x: auto;
                    white-space: pre-wrap;
                    word-break: break-word;
                }

                .event-error-message {
                    color: #f87171;
                    padding: 8px;
                    background: rgba(127, 29, 29, 0.3);
                    border-radius: 4px;
                    font-size: 12px;
                }

                .patch-op {
                    padding: 6px 8px;
                    margin-bottom: 4px;
                    background: rgba(30, 41, 59, 0.3);
                    border-radius: 3px;
                    font-size: 11px;
                    display: flex;
                    flex-wrap: wrap;
                    align-items: baseline;
                    gap: 6px;
                }

                .patch-index {
                    color: #64748b;
                    min-width: 30px;
                }

                .patch-type {
                    font-weight: 600;
                    padding: 1px 4px;
                    background: rgba(59, 130, 246, 0.2);
                    border-radius: 2px;
                    color: #93c5fd;
                }

                .patch-path {
                    color: #a5b4fc;
                    font-family: var(--djust-font-mono);
                }

                .patch-value {
                    width: 100%;
                    margin-top: 4px;
                }

                /* Empty state */
                .empty-state {
                    padding: 40px;
                    text-align: center;
                    color: #64748b;
                    font-style: italic;
                }

                /* List containers */
                .events-list, .network-list, .patches-list {
                    padding: 8px;
                }

                /* Performance Tree Styles */
                .performance-tree {
                    font-family: 'SF Mono', Monaco, monospace;
                    font-size: 12px;
                    line-height: 1.6;
                    color: #e2e8f0;
                    padding: 12px;
                    background: rgba(15, 23, 42, 0.5);
                    border-radius: 6px;
                    margin-top: 12px;
                }

                .timing-node {
                    margin-left: 20px;
                    padding: 4px 0;
                    border-left: 1px solid rgba(148, 163, 184, 0.2);
                    position: relative;
                }

                .timing-node:before {
                    content: '';
                    position: absolute;
                    left: -1px;
                    top: 14px;
                    width: 12px;
                    height: 1px;
                    background: rgba(148, 163, 184, 0.3);
                }

                .timing-node.root {
                    margin-left: 0;
                    border-left: none;
                }

                .timing-node.root:before {
                    display: none;
                }

                .timing-node-name {
                    font-weight: 600;
                    color: #f1f5f9;
                    margin-right: 8px;
                }

                .timing-duration {
                    padding: 2px 6px;
                    border-radius: 3px;
                    font-size: 11px;
                    font-weight: 500;
                    margin-right: 8px;
                }

                .timing-duration.timing-fast {
                    background: rgba(34, 197, 94, 0.2);
                    color: #86efac;
                }

                .timing-duration.timing-medium {
                    background: rgba(251, 191, 36, 0.2);
                    color: #fde047;
                }

                .timing-duration.timing-slow {
                    background: rgba(239, 68, 68, 0.2);
                    color: #fca5a5;
                }

                .timing-warning-icon {
                    margin-left: 8px;
                    cursor: pointer;
                    font-size: 14px;
                    display: inline-block;
                    transition: transform 0.2s ease;
                }

                .timing-warning-icon:hover {
                    transform: scale(1.2);
                }

                .timing-warnings-details {
                    margin: 8px 0 8px 20px;
                    padding: 8px;
                    background: rgba(15, 23, 42, 0.5);
                    border-left: 2px solid rgba(251, 146, 60, 0.5);
                    border-radius: 4px;
                }

                .timing-warning-item {
                    padding: 8px;
                    margin-bottom: 8px;
                    border-radius: 4px;
                    border-left: 3px solid;
                }

                .timing-warning-item:last-child {
                    margin-bottom: 0;
                }

                .timing-warning-item.severity-high {
                    border-left-color: #ef4444;
                    background: rgba(127, 29, 29, 0.2);
                }

                .timing-warning-item.severity-medium {
                    border-left-color: #f59e0b;
                    background: rgba(120, 53, 15, 0.2);
                }

                .timing-warning-item.severity-low {
                    border-left-color: #3b82f6;
                    background: rgba(30, 58, 138, 0.2);
                }

                .timing-warning-header {
                    font-weight: 600;
                    color: #fdba74;
                    margin-bottom: 4px;
                    font-size: 11px;
                }

                .timing-warning-type {
                    display: inline-block;
                }

                .timing-warning-message {
                    color: #f1f5f9;
                    font-size: 11px;
                    line-height: 1.5;
                }

                .timing-warning-recommendation {
                    margin-top: 6px;
                    padding: 6px;
                    background: rgba(16, 185, 129, 0.1);
                    border-left: 2px solid #10b981;
                    border-radius: 3px;
                    font-size: 10px;
                    color: #86efac;
                }

                .timing-metadata {
                    color: #94a3b8;
                    font-size: 11px;
                    margin-left: 8px;
                }

                .query-info {
                    background: rgba(168, 85, 247, 0.1);
                    color: #c084fc;
                    padding: 1px 4px;
                    border-radius: 3px;
                    font-size: 10px;
                    margin-left: 4px;
                }

                .memory-info {
                    background: rgba(59, 130, 246, 0.1);
                    color: #93c5fd;
                    padding: 1px 4px;
                    border-radius: 3px;
                    font-size: 10px;
                    margin-left: 4px;
                }

                .perf-warning-details {
                    margin-top: 4px;
                    padding: 8px;
                    background: rgba(239, 68, 68, 0.1);
                    border-left: 3px solid #ef4444;
                    border-radius: 3px;
                    font-size: 11px;
                    color: #fca5a5;
                }

                .perf-warning-title {
                    font-weight: 600;
                    margin-bottom: 4px;
                }

                .perf-warning-message {
                    opacity: 0.9;
                }

                /* Warnings Summary Styles */
                .warnings-summary {
                    background: rgba(15, 23, 42, 0.5);
                    border: 2px solid rgba(251, 146, 60, 0.3);
                    border-radius: 8px;
                    margin: 12px 8px;
                    overflow: hidden;
                }

                .warnings-header {
                    display: flex;
                    align-items: center;
                    gap: 10px;
                    padding: 12px 16px;
                    background: rgba(251, 146, 60, 0.1);
                    border-bottom: 1px solid rgba(251, 146, 60, 0.2);
                }

                .warnings-icon {
                    font-size: 20px;
                }

                .warnings-title {
                    font-weight: 600;
                    font-size: 14px;
                    color: #fdba74;
                }

                .warnings-count {
                    margin-left: auto;
                    padding: 2px 8px;
                    background: rgba(251, 146, 60, 0.2);
                    border-radius: 12px;
                    font-size: 12px;
                    font-weight: 600;
                    color: #fb923c;
                }

                .warnings-list {
                    padding: 8px;
                }

                .warning-group {
                    margin-bottom: 12px;
                }

                .warning-group:last-child {
                    margin-bottom: 0;
                }

                .warning-type-header {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    padding: 8px 12px;
                    background: rgba(30, 41, 59, 0.5);
                    border-radius: 6px;
                    margin-bottom: 6px;
                    font-size: 13px;
                    font-weight: 600;
                }

                .warning-type-name {
                    color: #f1f5f9;
                }

                .warning-type-count {
                    margin-left: auto;
                    padding: 2px 6px;
                    background: rgba(148, 163, 184, 0.2);
                    border-radius: 10px;
                    font-size: 11px;
                    color: #94a3b8;
                }

                .warning-item {
                    padding: 8px 12px;
                    margin-bottom: 4px;
                    border-left: 3px solid;
                    background: rgba(30, 41, 59, 0.3);
                    border-radius: 4px;
                    font-size: 12px;
                    line-height: 1.6;
                }

                .warning-item.severity-high {
                    border-left-color: #ef4444;
                    background: rgba(127, 29, 29, 0.2);
                }

                .warning-item.severity-medium {
                    border-left-color: #f59e0b;
                    background: rgba(120, 53, 15, 0.2);
                }

                .warning-item.severity-low {
                    border-left-color: #3b82f6;
                    background: rgba(30, 58, 138, 0.2);
                }

                .warning-message {
                    color: #f1f5f9;
                    margin-bottom: 4px;
                    font-weight: 500;
                }

                .warning-source {
                    font-size: 11px;
                    color: #94a3b8;
                    font-style: italic;
                    margin-bottom: 6px;
                }

                .warning-details {
                    display: flex;
                    flex-wrap: wrap;
                    gap: 8px;
                    margin-top: 6px;
                }

                .warning-detail {
                    padding: 2px 8px;
                    background: rgba(148, 163, 184, 0.15);
                    border-radius: 10px;
                    font-size: 11px;
                    color: #cbd5e1;
                }

                .warning-recommendation {
                    width: 100%;
                    padding: 6px 10px;
                    background: rgba(16, 185, 129, 0.1);
                    border-left: 2px solid #10b981;
                    border-radius: 3px;
                    font-size: 11px;
                    color: #86efac;
                    margin-top: 6px;
                }

                /* Enhanced recommendations list styles */
                .recommendations-list {
                    margin-top: 10px;
                    padding: 10px;
                    background: rgba(15, 23, 42, 0.6);
                    border-radius: 6px;
                    border: 1px solid rgba(59, 130, 246, 0.2);
                }

                .recommendations-header {
                    font-size: 12px;
                    font-weight: 600;
                    color: #e2e8f0;
                    margin-bottom: 10px;
                    padding-bottom: 6px;
                    border-bottom: 1px solid rgba(148, 163, 184, 0.2);
                }

                .recommendation-item {
                    padding: 10px;
                    margin-bottom: 8px;
                    border-radius: 4px;
                    background: rgba(30, 41, 59, 0.5);
                    border-left: 3px solid #64748b;
                }

                .recommendation-item:last-child {
                    margin-bottom: 0;
                }

                .recommendation-item.priority-high {
                    border-left-color: #f59e0b;
                    background: rgba(245, 158, 11, 0.08);
                }

                .recommendation-item.priority-medium {
                    border-left-color: #3b82f6;
                    background: rgba(59, 130, 246, 0.08);
                }

                .recommendation-item.priority-low {
                    border-left-color: #10b981;
                    background: rgba(16, 185, 129, 0.08);
                }

                .recommendation-title {
                    font-size: 12px;
                    font-weight: 600;
                    color: #f1f5f9;
                    margin-bottom: 4px;
                }

                .recommendation-description {
                    font-size: 11px;
                    color: #cbd5e1;
                    line-height: 1.5;
                    margin-bottom: 6px;
                }

                .recommendation-code {
                    background: rgba(15, 23, 42, 0.8);
                    padding: 8px 10px;
                    border-radius: 4px;
                    font-family: 'Monaco', 'Menlo', 'Ubuntu Mono', monospace;
                    font-size: 11px;
                    color: #a5f3fc;
                    overflow-x: auto;
                    white-space: pre-wrap;
                    word-break: break-all;
                }

                .warning-docs-link,
                .timing-warning-docs-link {
                    display: inline-block;
                    margin-top: 8px;
                    padding: 4px 10px;
                    background: rgba(59, 130, 246, 0.15);
                    border: 1px solid rgba(59, 130, 246, 0.3);
                    border-radius: 4px;
                    color: #93c5fd;
                    font-size: 11px;
                    text-decoration: none;
                    transition: all 0.2s ease;
                }

                .warning-docs-link:hover,
                .timing-warning-docs-link:hover {
                    background: rgba(59, 130, 246, 0.25);
                    border-color: rgba(59, 130, 246, 0.5);
                    color: #bfdbfe;
                }

                .warning-more {
                    padding: 6px 12px;
                    text-align: center;
                    font-size: 11px;
                    color: #64748b;
                    font-style: italic;
                }

                /* Performance Metrics Styles */
                .performance-metrics {
                    background: rgba(15, 23, 42, 0.5);
                    border: 2px solid rgba(59, 130, 246, 0.3);
                    border-radius: 8px;
                    margin: 12px 8px;
                    overflow: hidden;
                }

                .metrics-header {
                    display: flex;
                    align-items: center;
                    gap: 10px;
                    padding: 12px 16px;
                    background: rgba(59, 130, 246, 0.1);
                    border-bottom: 1px solid rgba(59, 130, 246, 0.2);
                }

                .metrics-icon {
                    font-size: 18px;
                }

                .metrics-title {
                    font-weight: 600;
                    font-size: 14px;
                    color: #93c5fd;
                }

                .metrics-grid {
                    display: grid;
                    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
                    gap: 12px;
                    padding: 12px;
                }

                .metric-card {
                    background: rgba(30, 41, 59, 0.5);
                    border: 1px solid rgba(148, 163, 184, 0.2);
                    border-radius: 6px;
                    padding: 12px;
                    transition: all 0.2s ease;
                }

                .metric-card:hover {
                    border-color: rgba(59, 130, 246, 0.4);
                    background: rgba(30, 41, 59, 0.7);
                }

                .metric-label {
                    font-size: 11px;
                    font-weight: 600;
                    color: #94a3b8;
                    text-transform: uppercase;
                    letter-spacing: 0.05em;
                    margin-bottom: 6px;
                }

                .metric-value {
                    font-size: 24px;
                    font-weight: 700;
                    color: #f1f5f9;
                    margin-bottom: 8px;
                    font-family: 'SF Mono', Monaco, monospace;
                }

                .metric-sparkline {
                    margin: 8px 0;
                    height: 20px;
                }

                .sparkline-svg {
                    width: 100%;
                    height: 20px;
                }

                .sparkline-empty {
                    font-size: 10px;
                    color: #64748b;
                    font-style: italic;
                    text-align: center;
                }

                .metric-chart {
                    margin: 8px 0;
                }

                .metric-bar {
                    width: 100%;
                    height: 8px;
                    background: rgba(148, 163, 184, 0.2);
                    border-radius: 4px;
                    overflow: hidden;
                }

                .metric-bar-fill {
                    height: 100%;
                    border-radius: 4px;
                    transition: width 0.3s ease;
                }

                .metric-bar-fill.bar-low {
                    background: linear-gradient(90deg, #10b981, #34d399);
                }

                .metric-bar-fill.bar-medium {
                    background: linear-gradient(90deg, #f59e0b, #fbbf24);
                }

                .metric-bar-fill.bar-high {
                    background: linear-gradient(90deg, #ef4444, #f87171);
                }

                .metric-details {
                    font-size: 11px;
                    color: #94a3b8;
                    margin-top: 6px;
                    line-height: 1.5;
                }

                .metric-details:last-child {
                    margin-bottom: 0;
                }

                /* WebSocket Statistics Styles (Phase 2.1) */
                .websocket-stats {
                    background: rgba(15, 23, 42, 0.5);
                    border: 2px solid rgba(59, 130, 246, 0.3);
                    border-radius: 8px;
                    margin: 8px 8px 16px 8px;
                    overflow: hidden;
                }

                .stats-header {
                    background: linear-gradient(135deg, rgba(59, 130, 246, 0.1) 0%, rgba(99, 102, 241, 0.1) 100%);
                    padding: 12px 16px;
                    border-bottom: 1px solid rgba(59, 130, 246, 0.2);
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }

                .stats-icon {
                    font-size: 18px;
                }

                .stats-title {
                    font-size: 13px;
                    font-weight: 600;
                    color: #60a5fa;
                }

                .stats-grid {
                    display: grid;
                    grid-template-columns: repeat(3, 1fr);
                    gap: 1px;
                    background: rgba(59, 130, 246, 0.1);
                    padding: 1px;
                }

                .djust-debug-panel .stat-item {
                    background: rgba(15, 23, 42, 0.8);
                    padding: 12px;
                    text-align: center;
                }

                .djust-debug-panel .stat-label {
                    font-size: 11px;
                    color: #94a3b8;
                    margin-bottom: 4px;
                    font-weight: 500;
                }

                .djust-debug-panel .stat-value {
                    font-size: 16px;
                    font-weight: 700;
                    color: #60a5fa;
                }

                .network-header-row {
                    padding: 12px 16px;
                    background: rgba(15, 23, 42, 0.5);
                    border-bottom: 1px solid rgba(59, 130, 246, 0.2);
                }

                .network-title {
                    font-size: 12px;
                    font-weight: 600;
                    color: #94a3b8;
                }

                /* Variables Tab Styles */
                .variables-container {
                    padding: 8px;
                }

                .variables-summary {
                    background: rgba(15, 23, 42, 0.5);
                    border: 2px solid rgba(139, 92, 246, 0.3);
                    border-radius: 8px;
                    margin-bottom: 16px;
                    overflow: hidden;
                }

                .djust-debug-panel .summary-header {
                    display: flex;
                    align-items: center;
                    gap: 10px;
                    padding: 12px 16px;
                    background: rgba(139, 92, 246, 0.1);
                    border-bottom: 1px solid rgba(139, 92, 246, 0.2);
                }

                .djust-debug-panel .summary-icon {
                    font-size: 18px;
                }

                .djust-debug-panel .summary-title {
                    font-weight: 600;
                    font-size: 14px;
                    color: #c4b5fd;
                }

                .djust-debug-panel .summary-count {
                    margin-left: auto;
                    padding: 2px 8px;
                    background: rgba(139, 92, 246, 0.2);
                    border-radius: 12px;
                    font-size: 12px;
                    font-weight: 600;
                    color: #a78bfa;
                }

                .djust-debug-panel .summary-stats {
                    display: grid;
                    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
                    gap: 12px;
                    padding: 12px 16px;
                }

                .djust-debug-panel .summary-stat {
                    text-align: center;
                }

                .djust-debug-panel .stat-label {
                    font-size: 11px;
                    color: #94a3b8;
                    margin-bottom: 4px;
                    text-transform: uppercase;
                    letter-spacing: 0.05em;
                }

                .djust-debug-panel .stat-value {
                    font-size: 18px;
                    font-weight: 700;
                    color: #c4b5fd;
                    font-family: 'SF Mono', Monaco, monospace;
                }

                .variables-list {
                    display: flex;
                    flex-direction: column;
                    gap: 8px;
                }

                .variable-item {
                    background: rgba(30, 41, 59, 0.5);
                    border: 1px solid rgba(148, 163, 184, 0.2);
                    border-radius: 6px;
                    overflow: hidden;
                    transition: all 0.2s ease;
                }

                .variable-item:hover {
                    border-color: rgba(139, 92, 246, 0.4);
                    background: rgba(30, 41, 59, 0.7);
                }

                .variable-item.expanded {
                    border-color: rgba(139, 92, 246, 0.5);
                }

                .variable-header {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    padding: 10px 12px;
                    cursor: pointer;
                    user-select: none;
                }

                .expand-icon {
                    font-size: 10px;
                    color: #94a3b8;
                    transition: transform 0.2s ease;
                    width: 12px;
                }

                .variable-item.expanded .expand-icon {
                    transform: rotate(90deg);
                }

                .djust-debug-panel .variable-name {
                    font-weight: 600;
                    color: #c4b5fd;
                    font-family: 'SF Mono', Monaco, monospace;
                    flex: 1;
                }

                .variable-type {
                    padding: 2px 8px;
                    background: rgba(148, 163, 184, 0.15);
                    border-radius: 10px;
                    font-size: 11px;
                    color: #cbd5e1;
                    font-family: 'SF Mono', Monaco, monospace;
                }

                .variable-size {
                    padding: 2px 8px;
                    background: rgba(59, 130, 246, 0.15);
                    border-radius: 10px;
                    font-size: 11px;
                    color: #93c5fd;
                    font-weight: 600;
                }

                .variable-percentage {
                    padding: 2px 8px;
                    background: rgba(139, 92, 246, 0.15);
                    border-radius: 10px;
                    font-size: 11px;
                    color: #c4b5fd;
                    font-weight: 600;
                    min-width: 45px;
                    text-align: center;
                }

                .variable-bar {
                    width: 100%;
                    height: 4px;
                    background: rgba(148, 163, 184, 0.2);
                }

                .variable-bar-fill {
                    height: 100%;
                    transition: width 0.3s ease;
                }

                .variable-bar-fill.var-bar-low {
                    background: linear-gradient(90deg, #10b981, #34d399);
                }

                .variable-bar-fill.var-bar-medium {
                    background: linear-gradient(90deg, #f59e0b, #fbbf24);
                }

                .variable-bar-fill.var-bar-high {
                    background: linear-gradient(90deg, #ef4444, #f87171);
                }

                .variable-details {
                    padding: 12px;
                    background: rgba(15, 23, 42, 0.5);
                    border-top: 1px solid rgba(148, 163, 184, 0.2);
                }

                .variable-section {
                    margin-bottom: 12px;
                }

                .variable-section:last-child {
                    margin-bottom: 0;
                }

                .variable-section-title {
                    font-size: 11px;
                    font-weight: 600;
                    color: #94a3b8;
                    text-transform: uppercase;
                    letter-spacing: 0.05em;
                    margin-bottom: 8px;
                }

                .variable-value {
                    background: rgba(0, 0, 0, 0.3);
                    padding: 8px;
                    border-radius: 4px;
                    font-size: 12px;
                    color: #e2e8f0;
                    font-family: 'SF Mono', Monaco, monospace;
                    overflow-x: auto;
                    max-height: 200px;
                    overflow-y: auto;
                }

                .variable-stats {
                    display: flex;
                    flex-direction: column;
                    gap: 6px;
                }

                .variable-stat {
                    font-size: 12px;
                    color: #cbd5e1;
                }

                .variable-stat strong {
                    color: #f1f5f9;
                    font-weight: 600;
                }

                /* --- Turn-Timing Flamebar Tab (#4521) --- */
                .djust-sr-only {
                    position: absolute;
                    width: 1px;
                    height: 1px;
                    padding: 0;
                    margin: -1px;
                    overflow: hidden;
                    clip: rect(0, 0, 0, 0);
                    white-space: nowrap;
                    border: 0;
                }

                .timings-toolbar {
                    display: flex;
                    flex-wrap: wrap;
                    align-items: center;
                    justify-content: space-between;
                    gap: 10px;
                    padding: 10px 12px;
                    margin-bottom: 8px;
                    background: rgba(30, 41, 59, 0.6);
                    border: 1px solid rgba(148, 163, 184, 0.2);
                    border-radius: 6px;
                }

                .timings-summary {
                    display: flex;
                    flex-wrap: wrap;
                    align-items: center;
                    gap: 12px;
                    font-size: 12px;
                    color: #cbd5e1;
                }

                .timings-stat strong {
                    color: #f8fafc;
                    font-family: 'SF Mono', Monaco, monospace;
                }

                .timings-stat-flagged strong {
                    color: #fbbf24;
                }

                .timings-controls {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }

                .timings-flagged-toggle {
                    padding: 4px 10px;
                    background: rgba(30, 41, 59, 0.8);
                    border: 1px solid rgba(148, 163, 184, 0.3);
                    border-radius: 4px;
                    color: #cbd5e1;
                    font-size: 11px;
                    cursor: pointer;
                }

                .timings-flagged-toggle.active {
                    background: rgba(245, 158, 11, 0.2);
                    border-color: rgba(245, 158, 11, 0.6);
                    color: #fcd34d;
                }

                .timings-flagged-toggle:focus-visible,
                .turn-row-header:focus-visible {
                    outline: 2px solid #60a5fa;
                    outline-offset: 2px;
                }

                .timings-legend {
                    display: flex;
                    flex-wrap: wrap;
                    align-items: center;
                    gap: 14px;
                    padding: 4px 4px 10px;
                    font-size: 11px;
                    color: #94a3b8;
                }

                .legend-item {
                    display: inline-flex;
                    align-items: center;
                    gap: 5px;
                }

                .legend-dot {
                    display: inline-block;
                    width: 8px;
                    height: 8px;
                    border-radius: 2px;
                    vertical-align: middle;
                    margin-right: 4px;
                }

                .legend-handler, .flamebar-seg-handler { background: #3b82f6; }
                .legend-render, .flamebar-seg-render { background: #10b981; }
                .legend-diff, .flamebar-seg-diff { background: #8b5cf6; }
                .legend-send, .flamebar-seg-send { background: #f59e0b; }
                .legend-db, .turn-flamebar-db-fill { background: #ec4899; }
                .flamebar-seg-other { background: #64748b; }

                .timings-list {
                    display: flex;
                    flex-direction: column;
                    gap: 6px;
                }

                .turn-row {
                    background: rgba(30, 41, 59, 0.5);
                    border: 1px solid rgba(148, 163, 184, 0.2);
                    border-radius: 6px;
                    overflow: hidden;
                }

                .turn-row.turn-row-warning {
                    border-left: 3px solid #f59e0b;
                }

                .turn-row.turn-row-error {
                    border-left: 3px solid #ef4444;
                }

                .turn-row-header {
                    width: 100%;
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    padding: 8px 10px;
                    background: transparent;
                    border: none;
                    color: #e2e8f0;
                    font: inherit;
                    text-align: left;
                    cursor: pointer;
                }

                .turn-row-header:hover {
                    background: rgba(51, 65, 85, 0.45);
                }

                .turn-event-name {
                    font-family: 'SF Mono', Monaco, monospace;
                    font-size: 12px;
                    font-weight: 600;
                    color: #93c5fd;
                    min-width: 96px;
                    max-width: 160px;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }

                .turn-transport-badge {
                    padding: 1px 6px;
                    border-radius: 4px;
                    font-family: 'SF Mono', Monaco, monospace;
                    font-size: 10px;
                    font-weight: 700;
                    flex-shrink: 0;
                }

                .turn-transport-badge.transport-ws {
                    background: rgba(59, 130, 246, 0.2);
                    color: #93c5fd;
                }

                .turn-transport-badge.transport-sse {
                    background: rgba(16, 185, 129, 0.2);
                    color: #6ee7b7;
                }

                .turn-transport-badge.transport-http {
                    background: rgba(245, 158, 11, 0.2);
                    color: #fcd34d;
                }

                .turn-flamebar-cell {
                    flex: 1;
                    min-width: 120px;
                }

                .turn-flamebar {
                    display: flex;
                    flex-direction: column;
                    gap: 2px;
                    width: 100%;
                }

                .turn-flamebar-compact {
                    width: 90px;
                    display: inline-flex;
                    vertical-align: middle;
                }

                .turn-flamebar-phases {
                    display: flex;
                    height: 12px;
                    border-radius: 3px;
                    overflow: hidden;
                    background: rgba(15, 23, 42, 0.65);
                }

                .turn-flamebar-compact .turn-flamebar-phases {
                    height: 8px;
                }

                .flamebar-seg {
                    display: block;
                    height: 100%;
                    min-width: 2px;
                }

                .turn-flamebar-db-track {
                    display: flex;
                    height: 4px;
                    border-radius: 2px;
                    overflow: hidden;
                    background: rgba(236, 72, 153, 0.14);
                }

                .turn-flamebar-db-fill {
                    display: block;
                    height: 100%;
                    min-width: 2px;
                }

                .turn-total-ms {
                    font-family: 'SF Mono', Monaco, monospace;
                    font-size: 12px;
                    font-weight: 700;
                    min-width: 58px;
                    text-align: right;
                    flex-shrink: 0;
                }

                .turn-metrics-inline {
                    display: flex;
                    align-items: center;
                    gap: 6px;
                    flex-shrink: 0;
                }

                .turn-metric-chip {
                    padding: 2px 6px;
                    border-radius: 4px;
                    background: rgba(15, 23, 42, 0.55);
                    border: 1px solid rgba(148, 163, 184, 0.18);
                    font-family: 'SF Mono', Monaco, monospace;
                    font-size: 10px;
                    color: #cbd5e1;
                    white-space: nowrap;
                }

                .turn-time {
                    font-family: 'SF Mono', Monaco, monospace;
                    font-size: 10px;
                    color: #64748b;
                    flex-shrink: 0;
                }

                .turn-row-highlights {
                    display: flex;
                    flex-wrap: wrap;
                    gap: 6px;
                    padding: 0 10px 8px 28px;
                }

                .turn-highlight-badge {
                    display: inline-flex;
                    align-items: center;
                    gap: 4px;
                    padding: 2px 8px;
                    border-radius: 10px;
                    font-size: 10px;
                    font-weight: 600;
                }

                .turn-highlight-badge.severity-warning {
                    background: rgba(245, 158, 11, 0.18);
                    border: 1px solid rgba(245, 158, 11, 0.45);
                    color: #fcd34d;
                }

                .turn-highlight-badge.severity-error {
                    background: rgba(239, 68, 68, 0.18);
                    border: 1px solid rgba(239, 68, 68, 0.5);
                    color: #fca5a5;
                }

                .turn-row-details {
                    padding: 10px 12px 12px;
                    background: rgba(15, 23, 42, 0.55);
                    border-top: 1px solid rgba(148, 163, 184, 0.18);
                }

                .turn-highlights-detail-list {
                    display: flex;
                    flex-direction: column;
                    gap: 6px;
                    margin-bottom: 10px;
                }

                .turn-highlight-callout {
                    padding: 8px 10px;
                    border-radius: 4px;
                    font-size: 11px;
                }

                .turn-highlight-callout.severity-warning {
                    background: rgba(245, 158, 11, 0.12);
                    border-left: 3px solid #f59e0b;
                }

                .turn-highlight-callout.severity-error {
                    background: rgba(239, 68, 68, 0.12);
                    border-left: 3px solid #ef4444;
                }

                .turn-highlight-callout-title {
                    font-weight: 700;
                    color: #f8fafc;
                    margin-bottom: 2px;
                }

                .turn-highlight-callout-detail {
                    color: #cbd5e1;
                }

                .turn-highlight-callout-advice {
                    margin-top: 4px;
                    color: #93c5fd;
                }

                .turn-breakdown-table {
                    width: 100%;
                    border-collapse: collapse;
                    font-size: 11px;
                    font-family: 'SF Mono', Monaco, monospace;
                }

                .turn-breakdown-table th,
                .turn-breakdown-table td {
                    padding: 5px 8px;
                    border-bottom: 1px solid rgba(148, 163, 184, 0.14);
                    text-align: left;
                    color: #e2e8f0;
                }

                .turn-breakdown-table thead th {
                    color: #94a3b8;
                    font-weight: 600;
                    text-transform: uppercase;
                    font-size: 10px;
                    letter-spacing: 0.04em;
                }

                .turn-breakdown-total th,
                .turn-breakdown-total td {
                    font-weight: 700;
                    color: #f8fafc;
                    background: rgba(30, 41, 59, 0.4);
                }

                .event-inline-flamebar {
                    display: inline-flex;
                    align-items: center;
                    margin: 0 4px;
                }
            `;

            document.head.appendChild(panelStyle);
            document.body.appendChild(this.panel);
        }
    });



    extendPanel(class extends DjustDebugPanel {
        registerTabs() {
            // Register default tabs
            this.registerTab('events', {
                name: 'Events',
                icon: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M8 1L2 9H6L5 15L14 7H9L10 1H8Z" stroke-linejoin="round"/></svg>',
                render: () => this.renderEventsTab()
            });

            this.registerTab('timings', {
                name: 'Timings',
                icon: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M2 3H10M2 8H14M2 13H7" stroke-linecap="round"/></svg>',
                render: () => this.renderTimingsTab()
            });

            this.registerTab('network', {
                name: 'Network',
                icon: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="8" r="7"/><path d="M2 8H14M8 1C6 3 6 5 6 8C6 11 6 13 8 15M8 1C10 3 10 5 10 8C10 11 10 13 8 15"/></svg>',
                render: () => this.renderNetworkTab()
            });

            this.registerTab('patches', {
                name: 'Patches',
                icon: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M2 2L14 14M14 2L2 14"/><rect x="5" y="5" width="6" height="6" stroke-dasharray="2 2"/></svg>',
                render: () => this.renderPatchesTab()
            });

            this.registerTab('components', {
                name: 'Components',
                icon: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2" y="2" width="5" height="5" rx="1"/><rect x="9" y="2" width="5" height="5" rx="1"/><rect x="2" y="9" width="5" height="5" rx="1"/><rect x="9" y="9" width="5" height="5" rx="1"/></svg>',
                render: () => this.renderComponentsTab()
            });

            this.registerTab('state', {
                name: 'State',
                icon: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M8 2V8L11 11M14 8C14 11.3 11.3 14 8 14C4.7 14 2 11.3 2 8C2 4.7 4.7 2 8 2C11.3 2 14 4.7 14 8Z"/></svg>',
                render: () => this.renderStateTab()
            });

            this.registerTab('handlers', {
                name: 'Handlers',
                icon: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M8 8C8 8 5 5 2 8L8 14L14 8C11 5 8 8 8 8Z"/><circle cx="8" cy="8" r="2"/></svg>',
                render: () => this.renderHandlersTab()
            });

            this.registerTab('variables', {
                name: 'Variables',
                icon: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M2 3H14V13H2V3Z"/><path d="M5 6H11M5 8H11M5 10H8"/></svg>',
                render: () => this.renderVariablesTab()
            });

            // Render tab buttons
            this.renderTabButtons();
        }

        registerTab(id, config) {
            this.tabs.set(id, config);
        }

        renderTabButtons() {
            const tabsContainer = this.panel.querySelector('.djust-tabs');
            tabsContainer.innerHTML = '';

            for (const [id, tab] of this.tabs) {
                const tabButton = document.createElement('div');
                tabButton.className = 'djust-tab';
                tabButton.dataset.tab = id;
                if (id === this.state.activeTab) {
                    tabButton.classList.add('active');
                }

                tabButton.innerHTML = `
                    <span class="djust-tab-icon">${tab.icon}</span>
                    <span class="djust-tab-name">${tab.name}</span>
                `;

                tabButton.addEventListener('click', () => this.switchTab(id));
                tabsContainer.appendChild(tabButton);
            }
        }

        switchTab(tabId) {
            this.state.activeTab = tabId;

            // Update active tab button
            this.panel.querySelectorAll('.djust-tab').forEach((tab) => {
                tab.classList.toggle('active', tab.dataset.tab === tabId);
            });

            // Render tab content
            this.renderTabContent();
        }

        renderTabContent() {
            const contentContainer = this.panel.querySelector('.djust-tab-content');
            const activeTab = this.tabs.get(this.state.activeTab);

            if (activeTab && activeTab.render) {
                contentContainer.innerHTML = activeTab.render();
            }
        }
    });



    extendPanel(class extends DjustDebugPanel {
        // Tab render methods
        renderEventsTab() {
            if (this.eventHistory.length === 0) {
                return '<div class="empty-state">No events captured yet. Interact with the page to see events.</div>';
            }

            const nameFilter = (this.state.filters.eventName || '').toLowerCase();
            const statusFilter = this.state.filters.eventStatus || 'all';
            const searchQuery = (this.state.searchQuery || '').toLowerCase();

            const filtered = this.eventHistory.filter((event) => {
                const eventName = (event.handler || event.name || 'unknown').toLowerCase();
                if (nameFilter && !eventName.includes(nameFilter)) return false;
                if (statusFilter === 'errors' && !event.error) return false;
                if (statusFilter === 'success' && event.error) return false;
                if (searchQuery) {
                    const errorStr = (event.error || '').toLowerCase();
                    const paramsStr = event.params ? JSON.stringify(event.params).toLowerCase() : '';
                    if (!eventName.includes(searchQuery) && !errorStr.includes(searchQuery) && !paramsStr.includes(searchQuery)) return false;
                }
                return true;
            });

            const hasActiveFilters = nameFilter || statusFilter !== 'all';

            return `
                <div class="events-filter-bar">
                    <input type="text"
                        class="events-filter-input"
                        placeholder="Filter by event name..."
                        value="${this.escapeHtml(this.state.filters.eventName || '')}"
                        oninput="window.djustDebugPanel.onEventNameFilter(this.value)" />
                    <select class="events-filter-select"
                        onchange="window.djustDebugPanel.onEventStatusFilter(this.value)">
                        <option value="all"${statusFilter === 'all' ? ' selected' : ''}>All</option>
                        <option value="errors"${statusFilter === 'errors' ? ' selected' : ''}>Errors only</option>
                        <option value="success"${statusFilter === 'success' ? ' selected' : ''}>Success only</option>
                    </select>
                    ${hasActiveFilters ? `<button class="events-filter-clear" onclick="window.djustDebugPanel.clearEventFilters()">Clear</button>` : ''}
                    <span class="events-filter-count">${filtered.length} / ${this.eventHistory.length}</span>
                </div>
                <div class="events-list">
                    ${filtered.length === 0 ? '<div class="empty-state">No events match the current filters.</div>' :
                    filtered.map((event, index) => {
                        const turnTiming = event.turnTiming || null;
                        const hasDetails = event.params || event.error || event.result || turnTiming;
                        const paramCount = event.params ? Object.keys(event.params).length : 0;

                        return `
                            <div class="event-item ${event.error ? 'error' : ''} ${hasDetails ? 'expandable' : ''}" data-index="${index}">
                                <div class="event-header" ${hasDetails ? 'onclick="window.djustDebugPanel.toggleExpand(this)"' : ''}>
                                    ${hasDetails ? '<span class="expand-icon">▶</span>' : ''}
                                    <span class="event-name">${this.escapeHtml(event.handler || event.name || 'unknown')}</span>
                                    ${event.element ? this.renderElementBadge(event.element) : ''}
                                    ${turnTiming ? `<span class="event-inline-flamebar">${this.renderFlamebarTrack(turnTiming, turnTiming.total, true)}</span>` : ''}
                                    ${turnTiming ? this.renderTurnHighlightBadges(turnTiming.highlights) : ''}
                                    ${event.duration ? `<span class="event-duration">${event.duration.toFixed(1)}ms</span>` : ''}
                                    ${paramCount > 0 ? `<span class="event-param-count">${paramCount} param${paramCount === 1 ? '' : 's'}</span>` : ''}
                                    ${event.error ? '<span class="event-status">❌</span>' : ''}
                                    ${(event.handler || event.name) ? `<button class="event-replay-btn" data-event-index="${this.eventHistory.indexOf(event)}" onclick="event.stopPropagation(); window.djustDebugPanel.replayEvent(${this.eventHistory.indexOf(event)}, this)" title="Replay this event">⟳</button>` : ''}
                                    <span class="event-time">${this.formatTime(event.timestamp)}</span>
                                </div>
                                ${hasDetails ? `
                                    <div class="event-details" style="display: none;">
                                        ${turnTiming ? `
                                            <div class="event-section">
                                                <div class="event-section-title">Turn Timing Breakdown:</div>
                                                ${this.renderTurnBreakdownTable(turnTiming)}
                                            </div>
                                        ` : ''}
                                        ${event.element ? `
                                            <div class="event-section">
                                                <div class="event-section-title">Element:</div>
                                                <div class="element-info">
                                                    <div><strong>&lt;${this.escapeHtml(event.element.tagName)}&gt;</strong></div>
                                                    ${event.element.id ? `<div>ID: ${this.escapeHtml(event.element.id)}</div>` : ''}
                                                    ${event.element.className ? `<div>Class: ${this.escapeHtml(event.element.className)}</div>` : ''}
                                                    ${event.element.text ? `<div>Text: "${this.escapeHtml(event.element.text)}"</div>` : ''}
                                                    ${Object.keys(event.element.attributes || {}).length > 0 ? `
                                                        <div>Attributes: ${Object.entries(event.element.attributes || {})
                                                            .map(([key, val]) => `${this.escapeHtml(key)}="${this.escapeHtml(val)}"`)
                                                            .join(', ')}</div>
                                                    ` : ''}
                                                </div>
                                            </div>
                                        ` : ''}
                                        ${event.params ? `
                                            <div class="event-section">
                                                <div class="event-section-title">Parameters:</div>
                                                <pre>${this.escapeHtml(JSON.stringify(event.params, null, 2))}</pre>
                                            </div>
                                        ` : ''}
                                        ${event.result ? `
                                            <div class="event-section">
                                                <div class="event-section-title">Result:</div>
                                                <pre>${this.escapeHtml(JSON.stringify(event.result, null, 2))}</pre>
                                            </div>
                                        ` : ''}
                                        ${event.error ? `
                                            <div class="event-section error">
                                                <div class="event-section-title">Error:</div>
                                                <div class="event-error-message">${this.escapeHtml(event.error)}</div>
                                            </div>
                                        ` : ''}
                                    </div>
                                ` : ''}
                            </div>
                        `;
                    }).join('')}
                </div>
            `;
        }

        onEventNameFilter(value) {
            this.state.filters.eventName = value;
            const caret = this.panel.querySelector('.events-filter-input')?.selectionStart;
            this.renderTabContent();
            // The render replaced the field that is being typed in.
            const input = this.panel.querySelector('.events-filter-input');
            if (input) {
                input.focus();
                if (typeof caret === 'number') input.setSelectionRange(caret, caret);
            }
        }

        onEventStatusFilter(value) {
            this.state.filters.eventStatus = value;
            this.renderTabContent();
        }

        clearEventFilters() {
            this.state.filters.eventName = '';
            this.state.filters.eventStatus = 'all';
            this.renderTabContent();
        }

        replayEvent(index, btnElement) {
            // eslint-disable-next-line security/detect-object-injection
            const event = this.eventHistory[index];
            if (!event) return;

            const handlerName = event.handler || event.name;
            if (!handlerName) return;

            const lv = window.djust && window.djust.liveViewInstance;
            if (!lv || !lv.sendEvent) {
                this.showReplayStatus(btnElement, 'error', 'No connection');
                return;
            }

            this.showReplayStatus(btnElement, 'pending', '');
            const sent = lv.sendEvent(handlerName, event.params || {});
            if (sent) {
                this.showReplayStatus(btnElement, 'success', '');
            } else {
                this.showReplayStatus(btnElement, 'error', 'Send failed');
            }
        }

        showReplayStatus(btnElement, status, message) {
            if (status === 'pending') {
                btnElement.textContent = '⏳';
                btnElement.classList.add('replay-pending');
            } else if (status === 'success') {
                btnElement.textContent = '✓';
                btnElement.classList.remove('replay-pending');
                btnElement.classList.add('replay-success');
            } else {
                btnElement.textContent = '✗';
                btnElement.classList.remove('replay-pending');
                btnElement.classList.add('replay-error');
                if (message) btnElement.title = message;
            }

            setTimeout(() => {
                btnElement.textContent = '⟳';
                btnElement.className = 'event-replay-btn';
                btnElement.title = 'Replay this event';
            }, 2000);
        }
    });



    extendPanel(class extends DjustDebugPanel {
        // ====================================================================
        // Turn-Timing Flamebar Tab (#4521)
        // ====================================================================

        _toNonNegNumber(val) {
            const n = Number(val);
            return Number.isFinite(n) && n > 0 ? n : 0;
        }

        _fallbackHint(reason) {
            switch (reason) {
                case 'no_patches':
                    return 'VDOM diff produced no patches (check dynamic root/conditional wrappers or unstable keys).';
                case 'patch_compression':
                case 'size':
                    return 'Patch count exceeded threshold; consider paginating large lists or adding data-key attributes.';
                case 'force_full_html':
                    return 'Handler set self._force_full_html = True; remove it if incremental patching suffices.';
                case 'static_render':
                    return 'View uses static_render = True, which intentionally skips VDOM diffing.';
                case 'digest_miss':
                    return 'Client DOM drifted from the HTTP fallback render digest; check client-side DOM mutations.';
                case 'opaque_patch':
                    return 'Patches touched a dj-update="ignore" or opaque subtree; isolate dynamic state outside it.';
                case 'patches_disabled':
                    return 'HTTP fallback patches are disabled via configuration.';
                default:
                    return 'Server returned full HTML instead of VDOM patches.';
            }
        }

        _highlightAdvice(kind, fallbackReason) {
            switch (kind) {
                case 'n_plus_one':
                    return 'Use select_related() / prefetch_related() in get_context_data() or the handler to collapse repeated queries.';
                case 'large_state':
                    return 'Store large collections on private attributes (_items) or paginate instead of serializing full lists in public state.';
                case 'full_html_fallback':
                    return this._fallbackHint(fallbackReason);
                case 'slow_turn':
                    return 'Inspect the dominant phase in the breakdown table below to focus optimization.';
                default:
                    return '';
            }
        }

        analyzeTurnHighlights(t) {
            const highlights = [];
            const dbQueries = Math.round(this._toNonNegNumber(t.db_queries));
            const dbMs = this._toNonNegNumber(t.db_ms);
            const nPlusOne = Math.round(this._toNonNegNumber(t.n_plus_one));
            const stateBytes = Math.round(this._toNonNegNumber(t.state_bytes));
            const retainedKb = this._toNonNegNumber(t.retained_kb);
            const totalMs = this._toNonNegNumber(t.total);
            const fallbackReason = t.fallback_reason ? String(t.fallback_reason) : null;

            if (nPlusOne >= 3 || dbQueries >= 15) {
                const severity = (nPlusOne >= 10 || dbQueries >= 25) ? 'error' : 'warning';
                const detail = nPlusOne >= 3
                    ? `${nPlusOne} repeated SELECT queries (${dbQueries} total, ${dbMs.toFixed(1)}ms)`
                    : `${dbQueries} queries in one turn (${dbMs.toFixed(1)}ms)`;
                highlights.push({
                    kind: 'n_plus_one',
                    severity,
                    label: 'N+1 query spike',
                    detail,
                });
            }

            if (stateBytes >= 32768 || retainedKb >= 256) {
                const severity = (stateBytes >= 131072 || retainedKb >= 1024) ? 'error' : 'warning';
                highlights.push({
                    kind: 'large_state',
                    severity,
                    label: 'Large state serialization',
                    detail: `${(stateBytes / 1024).toFixed(1)} KB serialized state (${retainedKb.toFixed(1)} KB retained)`,
                });
            }

            if (fallbackReason && fallbackReason !== 'first_render') {
                highlights.push({
                    kind: 'full_html_fallback',
                    severity: fallbackReason === 'no_patches' ? 'error' : 'warning',
                    label: 'Full-HTML fallback',
                    detail: this._fallbackHint(fallbackReason),
                });
            }

            if (totalMs >= 100) {
                const phases = [
                    ['db', dbMs],
                    ['handler', this._toNonNegNumber(t.handler)],
                    ['render', this._toNonNegNumber(t.render)],
                    ['diff', this._toNonNegNumber(t.diff)],
                    ['send', this._toNonNegNumber(t.send)],
                ];
                let dominant = phases[0];
                for (const phase of phases) {
                    if (phase[1] > dominant[1]) dominant = phase;
                }
                highlights.push({
                    kind: 'slow_turn',
                    severity: totalMs >= 300 ? 'error' : 'warning',
                    label: 'Slow turn',
                    detail: `${totalMs.toFixed(1)}ms total (dominated by ${dominant[0]}: ${dominant[1].toFixed(1)}ms)`,
                });
            }

            return highlights;
        }

        captureTurnTiming(rawTiming) {
            if (!rawTiming || typeof rawTiming !== 'object') return false;

            // Deduplicate identical turn_ids (e.g. WebSocket onmessage hook +
            // centralized handleServerResponse both invoking processDebugInfo).
            const turnId = rawTiming.turn_id != null ? String(rawTiming.turn_id) : null;
            if (turnId !== null) {
                if (!this._seenTurnIds) this._seenTurnIds = new Set();
                if (this._seenTurnIds.has(turnId)) return false;
                this._seenTurnIds.add(turnId);
                if (this._seenTurnIds.size > 500) {
                    const first = this._seenTurnIds.values().next().value;
                    this._seenTurnIds.delete(first);
                }
            }

            const handler = this._toNonNegNumber(rawTiming.handler);
            const render = this._toNonNegNumber(rawTiming.render);
            const diff = this._toNonNegNumber(rawTiming.diff);
            const send = this._toNonNegNumber(rawTiming.send);
            const dbMs = this._toNonNegNumber(rawTiming.db_ms);
            const dbQueries = Math.round(this._toNonNegNumber(rawTiming.db_queries));
            const patchBytes = Math.round(this._toNonNegNumber(rawTiming.patch_bytes));
            const htmlBytes = Math.round(this._toNonNegNumber(rawTiming.html_bytes));
            const patchCount = Math.round(this._toNonNegNumber(rawTiming.patch_count));
            const retainedKb = this._toNonNegNumber(rawTiming.retained_kb);
            const stateBytes = Math.round(this._toNonNegNumber(rawTiming.state_bytes));
            const nPlusOne = Math.round(this._toNonNegNumber(rawTiming.n_plus_one));
            const phaseSum = handler + render + diff + send;
            const total = Math.max(this._toNonNegNumber(rawTiming.total), phaseSum);
            const fallbackReason = rawTiming.fallback_reason ? String(rawTiming.fallback_reason) : null;
            const transport = rawTiming.transport ? String(rawTiming.transport).toLowerCase() : 'ws';

            const entry = {
                turn_id: turnId,
                event: rawTiming.event ? String(rawTiming.event) : 'render',
                transport,
                handler,
                db_queries: dbQueries,
                db_ms: dbMs,
                render,
                diff,
                send,
                total,
                patch_bytes: patchBytes,
                html_bytes: htmlBytes,
                patch_count: patchCount,
                retained_kb: retainedKb,
                state_bytes: stateBytes,
                fallback_reason: fallbackReason,
                n_plus_one: nPlusOne,
                timestamp: Number.isFinite(rawTiming.timestamp) ? rawTiming.timestamp : Date.now(),
            };

            if (Array.isArray(rawTiming.highlights) && rawTiming.highlights.length > 0) {
                entry.highlights = rawTiming.highlights
                    .filter((h) => h && typeof h === 'object')
                    .map((h) => ({
                        kind: String(h.kind || 'warning'),
                        severity: h.severity === 'error' ? 'error' : 'warning',
                        label: String(h.label || h.kind || 'Warning'),
                        detail: String(h.detail || ''),
                    }));
            } else {
                entry.highlights = this.analyzeTurnHighlights(entry);
            }

            if (!this.turnHistory) this.turnHistory = [];
            this.turnHistory.unshift(entry);
            const maxTurns = this.maxTurnHistory || this.config.maxHistory || 100;
            if (this.turnHistory.length > maxTurns) {
                this.turnHistory.pop();
            }

            // Attach onto the most recent matching event in eventHistory so the
            // Events tab also shows the inline stacked flamebar & highlights.
            if (Array.isArray(this.eventHistory) && this.eventHistory.length > 0) {
                const now = entry.timestamp;
                for (const ev of this.eventHistory.slice(0, 5)) {
                    const evName = ev.handler || ev.name;
                    if (!ev.turnTiming && evName === entry.event && Math.abs(now - (ev.timestamp || now)) < 5000) {
                        ev.turnTiming = entry;
                        break;
                    }
                }
            }

            // Count flagged highlights toward the footer warning counter.
            if (entry.highlights.length > 0) {
                this.warningCount += entry.highlights.length;
                this.updateCounter('warning-count', this.warningCount);
            }

            this.showActivity();
            if (this.state.activeTab === 'timings' || this.state.activeTab === 'events') {
                this.renderTabContent();
            }
            return true;
        }

        _percentileMs(values, pct) {
            if (!values || values.length === 0) return 0;
            const sorted = [...values].sort((a, b) => a - b);
            if (sorted.length === 1) return sorted[0];
            const k = (sorted.length - 1) * (pct / 100);
            const lo = Math.floor(k);
            const hi = Math.min(lo + 1, sorted.length - 1);
            const loVal = sorted.at(lo);
            const hiVal = sorted.at(hi);
            return loVal + (hiVal - loVal) * (k - lo);
        }

        renderFlamebarTrack(t, maxTotalMs, compact = false) {
            const total = Math.max(t.total || 0, 0);
            const phaseSum = t.handler + t.render + t.diff + t.send;
            const other = Math.max(0, total - phaseSum);
            const denom = Math.max(total, phaseSum, 0.01);
            const scaleMax = Math.max(maxTotalMs || total, total, 0.01);
            const barWidthPct = compact
                ? 100
                : Math.max(4, Math.min(100, (total / scaleMax) * 100));

            const phases = [
                { key: 'handler', label: 'Handler', ms: t.handler },
                { key: 'render', label: 'Render', ms: t.render },
                { key: 'diff', label: 'Diff', ms: t.diff },
                { key: 'send', label: 'Send', ms: t.send },
            ];
            if (other >= 0.05) {
                phases.push({ key: 'other', label: 'Other', ms: other });
            }

            const segmentsHtml = phases
                .filter(p => p.ms > 0)
                .map(p => {
                    const pct = Math.max(1.5, (p.ms / denom) * 100);
                    const tip = `${p.label}: ${p.ms.toFixed(2)}ms (${((p.ms / denom) * 100).toFixed(0)}%)`;
                    return `<span class="flamebar-seg flamebar-seg-${p.key}" data-phase="${p.key}" data-ms="${p.ms.toFixed(2)}" style="width: ${pct.toFixed(2)}%;" title="${this.escapeHtml(tip)}"></span>`;
                })
                .join('');

            const dbPct = t.db_ms > 0 ? Math.max(2, Math.min(100, (t.db_ms / denom) * 100)) : 0;
            const ariaSummary = `${t.event} (${t.transport.toUpperCase()}): ${total.toFixed(1)}ms total — handler ${t.handler.toFixed(1)}ms, render ${t.render.toFixed(1)}ms, diff ${t.diff.toFixed(1)}ms, send ${t.send.toFixed(1)}ms, DB ${t.db_queries} queries (${t.db_ms.toFixed(1)}ms)`;

            return `
                <div class="turn-flamebar ${compact ? 'turn-flamebar-compact' : ''}" role="img" aria-label="${this.escapeHtml(ariaSummary)}">
                    <div class="turn-flamebar-phases" style="width: ${barWidthPct.toFixed(1)}%;">
                        ${segmentsHtml || '<span class="flamebar-seg flamebar-seg-other" data-phase="other" data-ms="0.00" style="width: 100%;"></span>'}
                    </div>
                    ${t.db_ms > 0 ? `
                        <div class="turn-flamebar-db-track" style="width: ${barWidthPct.toFixed(1)}%;" title="${this.escapeHtml(`DB: ${t.db_queries} ${t.db_queries === 1 ? 'query' : 'queries'} (${t.db_ms.toFixed(2)}ms inside handler/render)`)}">
                            <span class="turn-flamebar-db-fill" data-phase="db" data-ms="${t.db_ms.toFixed(2)}" style="width: ${dbPct.toFixed(2)}%;"></span>
                        </div>
                    ` : ''}
                </div>
            `;
        }

        renderTurnHighlightBadges(highlights) {
            if (!Array.isArray(highlights) || highlights.length === 0) return '';
            return highlights.map(h => {
                const sev = h.severity === 'error' ? 'error' : 'warning';
                const kind = this.escapeHtml(h.kind || 'warning');
                return `<span class="turn-highlight-badge severity-${sev}" data-highlight-kind="${kind}" title="${this.escapeHtml(h.detail || h.label)}">⚠ ${this.escapeHtml(h.label)}</span>`;
            }).join('');
        }

        renderTurnBreakdownTable(t) {
            const total = Math.max(t.total || 0, 0.001);
            const pct = (ms) => `${Math.min(100, (ms / total) * 100).toFixed(1)}%`;
            const payloadLabel = t.fallback_reason || (t.html_bytes > 0 && t.patch_bytes === 0)
                ? 'Full HTML Payload'
                : 'Patch Payload';
            const payloadBytes = (t.html_bytes > 0 && t.patch_bytes === 0) ? t.html_bytes : t.patch_bytes;

            return `
                <table class="turn-breakdown-table">
                    <caption class="djust-sr-only">Per-phase timing and memory breakdown for ${this.escapeHtml(t.event)}</caption>
                    <thead>
                        <tr>
                            <th scope="col">Phase / Metric</th>
                            <th scope="col">Value</th>
                            <th scope="col">Share</th>
                        </tr>
                    </thead>
                    <tbody>
                        <tr>
                            <th scope="row"><span class="legend-dot legend-handler" aria-hidden="true"></span>Handler</th>
                            <td>${t.handler.toFixed(2)} ms</td>
                            <td>${pct(t.handler)}</td>
                        </tr>
                        <tr>
                            <th scope="row"><span class="legend-dot legend-db" aria-hidden="true"></span>DB Queries (nested)</th>
                            <td>${t.db_queries} ${t.db_queries === 1 ? 'query' : 'queries'} · ${t.db_ms.toFixed(2)} ms${t.n_plus_one >= 3 ? ` (${t.n_plus_one} repeated)` : ''}</td>
                            <td>${pct(t.db_ms)}</td>
                        </tr>
                        <tr>
                            <th scope="row"><span class="legend-dot legend-render" aria-hidden="true"></span>Render</th>
                            <td>${t.render.toFixed(2)} ms</td>
                            <td>${pct(t.render)}</td>
                        </tr>
                        <tr>
                            <th scope="row"><span class="legend-dot legend-diff" aria-hidden="true"></span>Diff (Rust VDOM)</th>
                            <td>${t.diff.toFixed(2)} ms</td>
                            <td>${pct(t.diff)}</td>
                        </tr>
                        <tr>
                            <th scope="row"><span class="legend-dot legend-send" aria-hidden="true"></span>Send (encode)</th>
                            <td>${t.send.toFixed(2)} ms</td>
                            <td>${pct(t.send)}</td>
                        </tr>
                        <tr class="turn-breakdown-total">
                            <th scope="row">Total Turn</th>
                            <td>${t.total.toFixed(2)} ms</td>
                            <td>100%</td>
                        </tr>
                        <tr>
                            <th scope="row">${this.escapeHtml(payloadLabel)}</th>
                            <td>${this.escapeHtml(this.formatBytes(payloadBytes))}${t.patch_count > 0 ? ` (${t.patch_count} ${t.patch_count === 1 ? 'patch' : 'patches'})` : ''}</td>
                            <td>${this.escapeHtml(t.transport.toUpperCase())}</td>
                        </tr>
                        <tr>
                            <th scope="row">Retained Memory</th>
                            <td>${t.retained_kb.toFixed(2)} KB</td>
                            <td>State: ${this.escapeHtml(this.formatBytes(t.state_bytes))}</td>
                        </tr>
                        ${t.fallback_reason ? `
                            <tr>
                                <th scope="row">Full-HTML Fallback Reason</th>
                                <td colspan="2"><code>${this.escapeHtml(t.fallback_reason)}</code></td>
                            </tr>
                        ` : ''}
                    </tbody>
                </table>
            `;
        }

        renderTimingsTab() {
            const history = this.turnHistory || [];
            if (history.length === 0) {
                return '<div class="empty-state">No turn timings captured yet. Interact with the page (WebSocket, SSE, or HTTP fallback) to stream per-turn phase flamebars.</div>';
            }

            const transportFilter = (this.state.filters && this.state.filters.timingTransport) || 'all';
            const flaggedOnly = !!(this.state.filters && this.state.filters.timingFlaggedOnly);
            const searchQuery = (this.state.searchQuery || '').toLowerCase();

            const filtered = history.filter((t) => {
                if (transportFilter !== 'all' && t.transport !== transportFilter) return false;
                if (flaggedOnly && (!t.highlights || t.highlights.length === 0)) return false;
                if (searchQuery) {
                    const haystack = [
                        t.event,
                        t.transport,
                        t.fallback_reason || '',
                        ...(t.highlights || []).map((h) => `${h.kind} ${h.label} ${h.detail}`),
                    ].join(' ').toLowerCase();
                    if (!haystack.includes(searchQuery)) return false;
                }
                return true;
            });

            const totals = filtered.map((t) => t.total);
            const maxTotalMs = totals.length > 0 ? Math.max(...totals, 1) : 1;
            const p50 = this._percentileMs(totals, 50);
            const p95 = this._percentileMs(totals, 95);
            const flaggedCount = history.filter((t) => t.highlights && t.highlights.length > 0).length;
            const hasActiveFilters = transportFilter !== 'all' || flaggedOnly;

            return `
                <div class="timings-toolbar">
                    <div class="timings-summary">
                        <span class="timings-stat">Turns: <strong>${filtered.length}</strong>${filtered.length !== history.length ? ` / ${history.length}` : ''}</span>
                        <span class="timings-stat">p50: <strong>${p50.toFixed(1)}ms</strong></span>
                        <span class="timings-stat">p95: <strong>${p95.toFixed(1)}ms</strong></span>
                        <span class="timings-stat">Max: <strong>${(totals.length ? Math.max(...totals) : 0).toFixed(1)}ms</strong></span>
                        ${flaggedCount > 0 ? `<span class="timings-stat timings-stat-flagged">Flagged: <strong>${flaggedCount}</strong></span>` : ''}
                    </div>
                    <div class="timings-controls">
                        <select class="events-filter-select timings-transport-select"
                            aria-label="Filter turns by transport"
                            onchange="window.djustDebugPanel.onTimingTransportFilter(this.value)">
                            <option value="all"${transportFilter === 'all' ? ' selected' : ''}>All transports</option>
                            <option value="ws"${transportFilter === 'ws' ? ' selected' : ''}>WebSocket</option>
                            <option value="sse"${transportFilter === 'sse' ? ' selected' : ''}>SSE</option>
                            <option value="http"${transportFilter === 'http' ? ' selected' : ''}>HTTP fallback</option>
                        </select>
                        <button type="button"
                            class="timings-flagged-toggle ${flaggedOnly ? 'active' : ''}"
                            aria-pressed="${flaggedOnly ? 'true' : 'false'}"
                            onclick="window.djustDebugPanel.toggleTimingFlaggedOnly()">
                            Flagged only (${flaggedCount})
                        </button>
                        ${hasActiveFilters ? '<button type="button" class="events-filter-clear" onclick="window.djustDebugPanel.clearTimingFilters()">Clear</button>' : ''}
                    </div>
                </div>
                <div class="timings-legend" aria-label="Flamebar phase legend">
                    <span class="legend-item"><span class="legend-dot legend-handler" aria-hidden="true"></span>Handler</span>
                    <span class="legend-item"><span class="legend-dot legend-render" aria-hidden="true"></span>Render</span>
                    <span class="legend-item"><span class="legend-dot legend-diff" aria-hidden="true"></span>Diff</span>
                    <span class="legend-item"><span class="legend-dot legend-send" aria-hidden="true"></span>Send</span>
                    <span class="legend-item"><span class="legend-dot legend-db" aria-hidden="true"></span>DB (nested)</span>
                </div>
                <div class="timings-list">
                    ${filtered.length === 0 ? '<div class="empty-state">No turns match the current filters.</div>' :
                    filtered.map((t, idx) => {
                        const hasHighlights = t.highlights && t.highlights.length > 0;
                        const hasErrorHighlight = hasHighlights && t.highlights.some((h) => h.severity === 'error');
                        const rowSeverity = hasErrorHighlight ? 'turn-row-error' : (hasHighlights ? 'turn-row-warning' : '');
                        const durationClass = t.total >= 300 ? 'timing-slow' : (t.total >= 100 ? 'timing-medium' : 'timing-fast');
                        const wireBytes = (t.html_bytes > 0 && t.patch_bytes === 0) ? t.html_bytes : t.patch_bytes;
                        const wireLabel = (t.html_bytes > 0 && t.patch_bytes === 0) ? 'HTML' : 'patch';

                        return `
                            <div class="turn-row ${rowSeverity}" data-turn-index="${idx}" data-transport="${this.escapeHtml(t.transport)}">
                                <button type="button" class="turn-row-header" aria-expanded="false" onclick="window.djustDebugPanel.toggleTurnRow(this)">
                                    <span class="expand-icon" aria-hidden="true">▶</span>
                                    <span class="turn-event-name">${this.escapeHtml(t.event)}</span>
                                    <span class="turn-transport-badge transport-${this.escapeHtml(t.transport)}">${this.escapeHtml(t.transport.toUpperCase())}</span>
                                    <span class="turn-flamebar-cell">${this.renderFlamebarTrack(t, maxTotalMs, false)}</span>
                                    <span class="turn-total-ms ${durationClass}">${t.total.toFixed(1)}ms</span>
                                    <span class="turn-metrics-inline">
                                        <span class="turn-metric-chip" title="Database queries and SQL time">${t.db_queries}q · ${t.db_ms.toFixed(1)}ms</span>
                                        <span class="turn-metric-chip" title="Wire payload size">${this.escapeHtml(this.formatBytes(wireBytes))} ${wireLabel}</span>
                                        <span class="turn-metric-chip" title="Retained view memory">${t.retained_kb.toFixed(1)} KB</span>
                                    </span>
                                    <span class="turn-time">${this.formatTime(t.timestamp)}</span>
                                </button>
                                ${hasHighlights ? `
                                    <div class="turn-row-highlights">
                                        ${this.renderTurnHighlightBadges(t.highlights)}
                                    </div>
                                ` : ''}
                                <div class="turn-row-details" style="display: none;">
                                    ${hasHighlights ? `
                                        <div class="turn-highlights-detail-list">
                                            ${t.highlights.map((h) => {
                                                const sev = h.severity === 'error' ? 'error' : 'warning';
                                                const advice = this._highlightAdvice(h.kind, t.fallback_reason);
                                                return `
                                                    <div class="turn-highlight-callout severity-${sev}" data-highlight-kind="${this.escapeHtml(h.kind)}">
                                                        <div class="turn-highlight-callout-title">⚠ ${this.escapeHtml(h.label)}</div>
                                                        <div class="turn-highlight-callout-detail">${this.escapeHtml(h.detail)}</div>
                                                        ${advice ? `<div class="turn-highlight-callout-advice">💡 ${this.escapeHtml(advice)}</div>` : ''}
                                                    </div>
                                                `;
                                            }).join('')}
                                        </div>
                                    ` : ''}
                                    ${this.renderTurnBreakdownTable(t)}
                                </div>
                            </div>
                        `;
                    }).join('')}
                </div>
            `;
        }

        toggleTurnRow(btnElement) {
            const row = btnElement && btnElement.closest ? btnElement.closest('.turn-row') : null;
            if (!row) return;
            const details = row.querySelector('.turn-row-details');
            const icon = btnElement.querySelector('.expand-icon');
            if (!details) return;
            const opening = details.style.display === 'none';
            details.style.display = opening ? 'block' : 'none';
            btnElement.setAttribute('aria-expanded', opening ? 'true' : 'false');
            if (icon) icon.textContent = opening ? '▼' : '▶';
            row.classList.toggle('expanded', opening);
        }

        onTimingTransportFilter(value) {
            this.state.filters.timingTransport = value || 'all';
            this.renderTabContent();
        }

        toggleTimingFlaggedOnly() {
            this.state.filters.timingFlaggedOnly = !this.state.filters.timingFlaggedOnly;
            this.renderTabContent();
        }

        clearTimingFilters() {
            this.state.filters.timingTransport = 'all';
            this.state.filters.timingFlaggedOnly = false;
            this.renderTabContent();
        }
    });



    extendPanel(class extends DjustDebugPanel {
        renderNetworkTab() {
            // Get WebSocket stats from liveview client (Phase 2.1: WebSocket Inspector)
            const stats = window.liveview && window.liveview.stats ? window.liveview.stats : null;
            const messages = stats ? stats.messages : this.networkHistory;

            if (messages.length === 0) {
                return '<div class="empty-state">No WebSocket messages captured yet.</div>';
            }

            // Calculate uptime
            const uptime = stats && stats.connectedAt ?
                Math.floor((Date.now() - stats.connectedAt) / 1000) : 0;
            const uptimeStr = uptime > 0 ?
                `${Math.floor(uptime / 60)}m ${uptime % 60}s` : 'N/A';

            // Filter messages by search query and compute count label
            const searchQuery = (this.state.searchQuery || '').toLowerCase();
            const filtered = searchQuery ? messages.filter((msg) => {
                const payload = msg.data || msg.payload;
                const type = msg.type || (payload ? (payload.type || payload.event || 'data') : 'unknown');
                const payloadStr = payload ? JSON.stringify(payload).toLowerCase() : '';
                return type.toLowerCase().includes(searchQuery) ||
                       (msg.direction || '').toLowerCase().includes(searchQuery) ||
                       payloadStr.includes(searchQuery);
            }) : messages;
            const countLabel = (searchQuery && filtered.length !== messages.length)
                ? filtered.length + ' / ' + messages.length
                : messages.length;

            return `
                ${stats ? `
                <div class="websocket-stats">
                    <div class="stats-header">
                        <span class="stats-icon">📡</span>
                        <span class="stats-title">WebSocket Statistics</span>
                    </div>
                    <div class="stats-grid">
                        <div class="stat-item">
                            <div class="stat-label">Messages Sent</div>
                            <div class="stat-value">${stats.sent}</div>
                        </div>
                        <div class="stat-item">
                            <div class="stat-label">Messages Received</div>
                            <div class="stat-value">${stats.received}</div>
                        </div>
                        <div class="stat-item">
                            <div class="stat-label">Bytes Sent</div>
                            <div class="stat-value">${this.formatBytes(stats.sentBytes)}</div>
                        </div>
                        <div class="stat-item">
                            <div class="stat-label">Bytes Received</div>
                            <div class="stat-value">${this.formatBytes(stats.receivedBytes)}</div>
                        </div>
                        <div class="stat-item">
                            <div class="stat-label">Reconnections</div>
                            <div class="stat-value">${stats.reconnections}</div>
                        </div>
                        <div class="stat-item">
                            <div class="stat-label">Uptime</div>
                            <div class="stat-value">${uptimeStr}</div>
                        </div>
                        ${(window.djust && window.djust._simulatedLatency > 0) ? `
                        <div class="stat-item">
                            <div class="stat-label">Sim. Latency</div>
                            <div class="stat-value" style="color: #f59e0b;">~${window.djust._simulatedLatency}ms</div>
                        </div>
                        ` : ''}
                    </div>
                </div>
                ` : ''}
                ${(typeof this.renderLatencyControls === 'function') ? this.renderLatencyControls() : ''}
                <div class="network-list">
                    <div class="network-header-row">
                        <span class="network-title">Recent Messages (${countLabel})</span>
                    </div>
                    ${filtered.map((msg, index) => {
                        const hasPayload = msg.data || (msg.payload && Object.keys(msg.payload).length > 0);
                        const hasDebugInfo = msg.payload && msg.payload._debug;
                        const payload = msg.data || msg.payload;
                        const type = msg.type || (payload ? (payload.type || payload.event || 'data') : 'unknown');
                        const payloadJson = hasPayload ? this.escapeHtml(JSON.stringify(payload, null, 2)) : '';

                        return `
                            <div class="network-item ${this.escapeHtml(msg.direction)} ${hasPayload ? 'expandable' : ''}" data-index="${index}">
                                <div class="network-header" ${hasPayload ? 'onclick="window.djustDebugPanel.toggleExpand(this)"' : ''}>
                                    ${hasPayload ? '<span class="expand-icon">▶</span>' : ''}
                                    <span class="network-direction ${this.escapeHtml(msg.direction)}">${msg.direction === 'sent' ? '↑' : '↓'}</span>
                                    <span class="network-type">${this.escapeHtml(type)}</span>
                                    ${hasDebugInfo ? '<span class="network-debug">🐛</span>' : ''}
                                    <span class="network-size">${this.formatBytes(msg.size)}</span>
                                    <span class="network-time">${this.formatTime(msg.timestamp)}</span>
                                </div>
                                ${hasPayload ? `
                                    <div class="network-details" style="display: none;">
                                        <div class="network-payload">
                                            <button class="network-copy-btn" onclick="window.djustDebugPanel.copyNetworkPayload(this, ${messages.indexOf(msg)})">Copy JSON</button>
                                            <pre>${payloadJson}</pre>
                                        </div>
                                    </div>
                                ` : ''}
                            </div>
                        `;
                    }).join('')}
                </div>
            `;
        }

        copyNetworkPayload(btnElement, index) {
            const stats = window.liveview && window.liveview.stats ? window.liveview.stats : null;
            const messages = stats ? stats.messages : this.networkHistory;
            // eslint-disable-next-line security/detect-object-injection
            const msg = messages[index];
            if (!msg) return;

            const payload = msg.data || msg.payload;
            const json = JSON.stringify(payload, null, 2);

            navigator.clipboard.writeText(json).then(() => {
                const original = btnElement.textContent;
                btnElement.textContent = 'Copied!';
                btnElement.classList.add('copied');
                setTimeout(() => {
                    btnElement.textContent = original;
                    btnElement.classList.remove('copied');
                }, 1500);
            }).catch(() => {
                btnElement.textContent = 'Failed';
                setTimeout(() => { btnElement.textContent = 'Copy JSON'; }, 1500);
            });
        }
    });



    extendPanel(class extends DjustDebugPanel {
        renderPatchesTab() {
            if (this.patchHistory.length === 0) {
                return '<div class="empty-state">No DOM patches applied yet. Interact with the page to see patches.</div>';
            }

            // Collect all warnings from recent patches
            const recentWarnings = this.collectRecentWarnings();

            return `
                ${this.renderPerformanceMetrics()}
                ${recentWarnings.length > 0 ? this.renderWarningsSummary(recentWarnings) : ''}
                <div class="patches-list">
                    ${(() => {
                        const searchQuery = (this.state.searchQuery || '').toLowerCase();
                        return this.patchHistory.filter((entry) => {
                            if (!searchQuery) return true;
                            const types = entry.patches ? entry.patches.map((p) => p.type || p.op || 'update').join(' ').toLowerCase() : '';
                            const paths = entry.patches ? entry.patches.map((p) => p.path || '').join(' ').toLowerCase() : '';
                            const values = entry.patches ? entry.patches.map((p) => p.value != null ? JSON.stringify(p.value) : '').join(' ').toLowerCase() : '';
                            return types.includes(searchQuery) || paths.includes(searchQuery) || values.includes(searchQuery);
                        });
                    })().map((entry, index) => {
                        const hasDetails = entry.patches && entry.patches.length > 0;
                        const patchTypes = [...new Set(entry.patches.map((p) => p.type || p.op || 'update'))];

                        return `
                            <div class="patch-item ${hasDetails ? 'expandable' : ''}" data-index="${index}">
                                <div class="patch-header" ${hasDetails ? 'onclick="window.djustDebugPanel.toggleExpand(this)"' : ''}>
                                    ${hasDetails ? '<span class="expand-icon">▶</span>' : ''}
                                    <span class="patch-count">${this.escapeHtml(entry.count)} patch${entry.count === 1 ? '' : 'es'}</span>
                                    <span class="patch-types">[${this.escapeHtml(patchTypes.join(', '))}]</span>
                                    ${this.renderTimingBadges(entry.timing)}
                                    <span class="patch-time">${this.formatTime(entry.timestamp)}</span>
                                </div>
                                ${hasDetails ? `
                                    <div class="patch-details" style="display: none;">
                                        ${entry.performance ? this.renderPerformanceTree(entry.performance) : ''}
                                        ${entry.patches.map((patch, pIdx) => `
                                            <div class="patch-op">
                                                <span class="patch-index">#${pIdx + 1}</span>
                                                <span class="patch-type">${this.escapeHtml(patch.type || patch.op || 'unknown')}</span>
                                                ${patch.path ? `<span class="patch-path">${this.escapeHtml(patch.path)}</span>` : ''}
                                                ${patch.value ? `
                                                    <div class="patch-value">
                                                        <pre>${this.escapeHtml(typeof patch.value === 'string' ?
                                                            (patch.value.length > 200 ? patch.value.substring(0, 200) + '...' : patch.value) :
                                                            JSON.stringify(patch.value, null, 2))}</pre>
                                                    </div>
                                                ` : ''}
                                            </div>
                                        `).join('')}
                                    </div>
                                ` : ''}
                            </div>
                        `;
                    }).join('')}
                </div>
            `;
        }
    });



    extendPanel(class extends DjustDebugPanel {
        renderComponentsTab() {
            if (!this.components) {
                return '<div class="empty-state">No components detected. Components will appear after the view is mounted.</div>';
            }

            return `
                <div class="components-tree">
                    ${this.renderComponentNode(this.components)}
                </div>
            `;
        }

        renderComponentNode(component, level = 0) {
            if (!component) return '';

            return `
                <div class="component-node" style="padding-left: ${level * 20}px">
                    <div class="component-header">
                        <span class="component-name">${this.escapeHtml(component.name || 'Unknown')}</span>
                        <span class="component-type">${this.escapeHtml(component.type || 'Component')}</span>
                    </div>
                    ${component.state ? `
                        <div class="component-state" style="padding-left: ${(level + 1) * 20}px">
                            <pre>${this.escapeHtml(JSON.stringify(component.state, null, 2))}</pre>
                        </div>
                    ` : ''}
                    ${component.children ? component.children.map((child) =>
                        this.renderComponentNode(child, level + 1)
                    ).join('') : ''}
                </div>
            `;
        }

        renderComponentTree(components, level = 0) {
            return components.map((comp) => `
                <div class="component-node" style="padding-left: ${level * 20}px">
                    <div class="component-header">
                        <span class="component-name">${this.escapeHtml(comp.name)}</span>
                        <span class="component-type">${this.escapeHtml(comp.type)}</span>
                    </div>
                    ${comp.children ? this.renderComponentTree(comp.children, level + 1) : ''}
                </div>
            `).join('');
        }
    });



    extendPanel(class extends DjustDebugPanel {
        renderStateSizeSection() {
            const debugInfo = window.DJUST_DEBUG_INFO;
            if (!debugInfo || !debugInfo.state_sizes) return '';

            const sizes = debugInfo.state_sizes;
            const keys = Object.keys(sizes);
            if (keys.length === 0) return '';

            const rows = keys.map(key => {
                // eslint-disable-next-line security/detect-object-injection
                const info = sizes[key];
                return `
                    <tr>
                        <td style="padding: 4px 8px; border-bottom: 1px solid #1e293b; font-family: monospace; font-size: 11px;">${this.escapeHtml(key)}</td>
                        <td style="padding: 4px 8px; border-bottom: 1px solid #1e293b; text-align: right; font-size: 11px;">${this.formatBytes(info.memory)}</td>
                        <td style="padding: 4px 8px; border-bottom: 1px solid #1e293b; text-align: right; font-size: 11px;">${this.formatBytes(info.serialized)}</td>
                    </tr>
                `;
            }).join('');

            return `
                <div class="state-size-breakdown" style="margin-bottom: 16px;">
                    <div class="state-timeline-header" style="margin-bottom: 8px;">
                        <div class="state-timeline-title">
                            <span>Size Breakdown</span>
                            <span class="state-count">${keys.length} variable${keys.length === 1 ? '' : 's'}</span>
                        </div>
                    </div>
                    <table style="width: 100%; border-collapse: collapse; font-size: 12px;">
                        <thead>
                            <tr style="color: #94a3b8; text-transform: uppercase; font-size: 10px;">
                                <th style="padding: 4px 8px; text-align: left; border-bottom: 1px solid #334155;">Variable</th>
                                <th style="padding: 4px 8px; text-align: right; border-bottom: 1px solid #334155;">Memory</th>
                                <th style="padding: 4px 8px; text-align: right; border-bottom: 1px solid #334155;">Serialized</th>
                            </tr>
                        </thead>
                        <tbody>${rows}</tbody>
                    </table>
                </div>
            `;
        }

        renderStateTab() {
            const sizeSection = this.renderStateSizeSection();
            const searchQuery = (this.state.searchQuery || '').toLowerCase();
            const filtered = searchQuery
                ? this.stateHistory.filter((entry) => {
                    const trigger = (entry.trigger || '').toLowerCase();
                    const eventName = (entry.eventName || '').toLowerCase();
                    const stateStr = JSON.stringify(entry.state || {}).toLowerCase();
                    return trigger.includes(searchQuery) ||
                           eventName.includes(searchQuery) ||
                           stateStr.includes(searchQuery);
                })
                : this.stateHistory;

            if (this.stateHistory.length === 0) {
                return `
                    ${sizeSection}
                    <div class="empty-state">
                        <p>No state changes recorded yet.</p>
                        <p style="font-size: 11px; margin-top: 10px; color: #64748b;">
                            State changes will appear here as you interact with the view.
                        </p>
                    </div>
                `;
            }

            const countLabel = (searchQuery && filtered.length !== this.stateHistory.length)
                ? `${filtered.length} / ${this.stateHistory.length}`
                : `${this.stateHistory.length}`;

            return `
                ${sizeSection}
                <div class="state-timeline-container">
                    <div class="state-timeline-header">
                        <div class="state-timeline-title">
                            <span class="timeline-icon">🕐</span>
                            <span>State Timeline</span>
                            <span class="state-count">${countLabel} change${this.stateHistory.length === 1 ? '' : 's'}</span>
                        </div>
                        <button class="clear-state-btn share-state-btn" title="Copy a bug capture of the latest event" onclick="window.djustDebugPanel.shareStateEntry(0)">
                            Share latest
                        </button>
                        <button class="clear-state-btn" onclick="window.djustDebugPanel.clearStateHistory()">
                            Clear History
                        </button>
                    </div>
                    <div class="state-timeline-list">
                        ${filtered.map((entry, index) => {
                            const origIndex = this.stateHistory.indexOf(entry);
                            const prevEntry = this.stateHistory[origIndex + 1];
                            const changes = this.computeStateDiff(prevEntry?.state, entry.state);
                            const hasChanges = changes.length > 0;
                            const isExpanded = entry._expanded || false;

                            return `
                                <div class="state-entry ${hasChanges ? 'has-changes' : ''} ${isExpanded ? 'expanded' : ''}" data-index="${index}">
                                    <div class="state-entry-header" onclick="window.djustDebugPanel.toggleStateEntry(${origIndex})">
                                        <span class="expand-icon">▶</span>
                                        <span class="state-trigger ${entry.trigger === 'mount' ? 'trigger-mount' : 'trigger-event'}">
                                            ${entry.trigger === 'mount' ? '🚀' : '⚡'} ${entry.trigger}
                                        </span>
                                        ${entry.eventName ? `<span class="state-event-name">${this.escapeHtml(entry.eventName)}</span>` : ''}
                                        <span class="state-change-count">${changes.length} change${changes.length === 1 ? '' : 's'}</span>
                                        <span class="state-time">${this.formatTime(entry.timestamp)}</span>
                                    </div>
                                    <div class="state-entry-details" style="display: ${isExpanded ? 'block' : 'none'};">
                                        ${hasChanges ? `
                                            <div class="state-changes">
                                                <div class="state-section-title">Changes</div>
                                                ${changes.map(change => `
                                                    <div class="state-change-item ${change.type}">
                                                        <span class="change-type-badge ${change.type}">${change.type}</span>
                                                        <span class="change-key">${this.escapeHtml(change.key)}</span>
                                                        ${change.type !== 'removed' ? `
                                                            <div class="change-values">
                                                                ${change.type === 'modified' ? `
                                                                    <div class="change-before">
                                                                        <span class="change-label">Before:</span>
                                                                        <pre>${this.formatStateValue(change.before)}</pre>
                                                                    </div>
                                                                ` : ''}
                                                                <div class="change-after">
                                                                    <span class="change-label">${change.type === 'modified' ? 'After:' : 'Value:'}</span>
                                                                    <pre>${this.formatStateValue(change.after)}</pre>
                                                                </div>
                                                            </div>
                                                        ` : `
                                                            <div class="change-values">
                                                                <div class="change-before">
                                                                    <span class="change-label">Was:</span>
                                                                    <pre>${this.formatStateValue(change.before)}</pre>
                                                                </div>
                                                            </div>
                                                        `}
                                                    </div>
                                                `).join('')}
                                            </div>
                                        ` : `
                                            <div class="no-changes">No state changes detected</div>
                                        `}
                                        <div class="state-snapshot">
                                            <div class="state-section-title">Full State Snapshot</div>
                                            <pre class="state-snapshot-content">${this.formatStateValue(entry.state)}</pre>
                                        </div>
                                        <button class="clear-state-btn share-state-btn" title="Copy a bug capture of this event" onclick="event.stopPropagation(); window.djustDebugPanel.shareStateEntry(${origIndex})">Share</button>
                                    </div>
                                </div>
                            `;
                        }).join('')}
                    </div>
                </div>
            `;
        }

        captureState(trigger, eventName = null, state = null, patches = null) {
            // Capture current state from variables if not provided
            const currentState = state || (this.variables ? { ...this.variables } : {});
            const now = Date.now();

            // Deduplication: skip if same event was captured within 100ms
            // This prevents duplicate entries from logEvent() and processDebugInfo()
            if (this.stateHistory.length > 0) {
                const lastEntry = this.stateHistory[0];
                const timeDiff = now - lastEntry.timestamp;
                if (timeDiff < 100 && lastEntry.eventName === eventName && lastEntry.trigger === trigger) {
                    if (Array.isArray(patches) && !lastEntry.patches) {
                        lastEntry.patches = this.cloneState(patches);
                    }
                    return; // Skip duplicate
                }
            }

            const entry = {
                trigger: trigger,
                eventName: eventName,
                state: this.cloneState(currentState),
                // The patches this event's response carried (``_debug.patches``),
                // so the Share button can put the real patches in a capture.
                patches: Array.isArray(patches) ? this.cloneState(patches) : null,
                timestamp: now,
                _expanded: false
            };

            this.stateHistory.unshift(entry);

            // Keep within limit
            if (this.stateHistory.length > this.maxStateHistory) {
                this.stateHistory.pop();
            }

            // Update tab if active
            if (this.state.activeTab === 'state') {
                this.renderTabContent();
            }
        }

        cloneState(state) {
            // Deep clone the state to avoid reference issues
            try {
                return JSON.parse(JSON.stringify(state));
            } catch (_e) {
                // Fallback for non-serializable values
                const clone = Object.create(null); // no prototype to pollute
                const UNSAFE_KEYS = new Set(['__proto__', 'constructor', 'prototype']);
                for (const key of Object.keys(state)) {
                    if (UNSAFE_KEYS.has(key)) continue; // skip prototype-polluting keys
                    const safeKey = String(key);
                    try {
                        Object.defineProperty(clone, safeKey, { // codeql[js/remote-property-injection] -- safeKey is String-coerced and filtered through UNSAFE_KEYS; clone has null prototype
                            // eslint-disable-next-line security/detect-object-injection
                            value: JSON.parse(JSON.stringify(state[key])),
                            writable: true, enumerable: true, configurable: true
                        });
                    } catch {
                        Object.defineProperty(clone, safeKey, { // codeql[js/remote-property-injection] -- safeKey is String-coerced and filtered through UNSAFE_KEYS; clone has null prototype
                            // eslint-disable-next-line security/detect-object-injection
                            value: String(state[key]),
                            writable: true, enumerable: true, configurable: true
                        });
                    }
                }
                return clone;
            }
        }

        computeStateDiff(prevState, currentState) {
            const changes = [];

            if (!prevState) {
                // Initial state - all keys are "added"
                for (const key in currentState) {
                    changes.push({
                        type: 'added',
                        key: key,
                        before: undefined,
                        // eslint-disable-next-line security/detect-object-injection
                        after: currentState[key]
                    });
                }
                return changes;
            }

            // Check for modified and removed keys
            for (const key in prevState) {
                if (!(key in currentState)) {
                    changes.push({
                        type: 'removed',
                        key: key,
                        // eslint-disable-next-line security/detect-object-injection
                        before: prevState[key],
                        after: undefined
                    });
                // eslint-disable-next-line security/detect-object-injection
                } else if (JSON.stringify(prevState[key]) !== JSON.stringify(currentState[key])) {
                    changes.push({
                        type: 'modified',
                        key: key,
                        // eslint-disable-next-line security/detect-object-injection
                        before: prevState[key],
                        // eslint-disable-next-line security/detect-object-injection
                        after: currentState[key]
                    });
                }
            }

            // Check for added keys
            for (const key in currentState) {
                if (!(key in prevState)) {
                    changes.push({
                        type: 'added',
                        key: key,
                        before: undefined,
                        // eslint-disable-next-line security/detect-object-injection
                        after: currentState[key]
                    });
                }
            }

            return changes;
        }

        formatStateValue(value) {
            if (value === undefined) return 'undefined';
            if (value === null) return 'null';
            try {
                const json = JSON.stringify(value, null, 2);
                // Truncate very long values
                let result = json;
                if (json.length > 500) {
                    result = json.substring(0, 500) + '\n... (truncated)';
                }
                // Escape HTML to prevent XSS
                return this.escapeHtml(result);
            } catch (_e) {
                return this.escapeHtml(String(value));
            }
        }

        toggleStateEntry(index) {
            if (index >= 0 && index < this.stateHistory.length) {
                // eslint-disable-next-line security/detect-object-injection
                this.stateHistory[index]._expanded = !this.stateHistory[index]._expanded;
                this.renderTabContent();
            }
        }

        // Bug capture (#4184): the Share button encodes a ``djbug1.`` blob from
        // the history this tab already holds, entirely in the browser. The
        // states are the debug panel's own variables (the redacted debug
        // projection for an explicit view), reduced to their displayed values;
        // the patches are the ones the event's response carried. The format is
        // the one ``djust.bug_capture.BugCapture.decode``, the replay viewer and
        // ``djust replay`` read.
        buildBugCapture(index) {
            // eslint-disable-next-line security/detect-object-injection
            const entry = this.stateHistory[index];
            if (!entry) return null;
            const plain = (state) => {
                const out = {};
                for (const [name, desc] of Object.entries(state || {})) {
                    // eslint-disable-next-line security/detect-object-injection
                    out[name] = (desc && typeof desc === 'object' && 'value' in desc) ? desc.value : desc;
                }
                return out;
            };
            const before = plain(this.stateHistory[index + 1]?.state);
            const after = plain(entry.state);
            const cfg = (window.DJUST_DEBUG_INFO && window.DJUST_DEBUG_INFO.config) || {};
            const scrub = Array.isArray(cfg.bugCaptureScrub) ? cfg.bugCaptureScrub : [];
            const scrubbed = [];
            for (const name of scrub) {
                if (typeof name !== 'string') continue;
                if (Object.prototype.hasOwnProperty.call(before, name) ||
                    Object.prototype.hasOwnProperty.call(after, name)) {
                    // eslint-disable-next-line security/detect-object-injection
                    delete before[name];
                    // eslint-disable-next-line security/detect-object-injection
                    delete after[name];
                    scrubbed.push(name);
                }
            }
            return {
                event_name: entry.eventName || '',
                scrubbed_fields: scrubbed,
                state_after: after,
                state_before: before,
                v: 'djbug1',
                vdom_patches: Array.isArray(entry.patches) ? entry.patches : [],
            };
        }

        encodeBugCapture(capture) {
            // Keys sorted at every level, as BugCapture.encode does, so the
            // same capture gives the same blob on either side.
            const sorted = (value) => {
                if (Array.isArray(value)) return value.map(sorted);
                if (value && typeof value === 'object') {
                    const out = {};
                    // eslint-disable-next-line security/detect-object-injection
                    for (const key of Object.keys(value).sort()) out[key] = sorted(value[key]);
                    return out;
                }
                return value;
            };
            const bytes = new TextEncoder().encode(JSON.stringify(sorted(capture)));
            let binary = '';
            for (const b of bytes) binary += String.fromCharCode(b);
            const b64 = btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
            return 'djbug1.' + b64;
        }

        shareStateEntry(index) {
            const capture = this.buildBugCapture(index);
            if (!capture) return null;
            const blob = this.encodeBugCapture(capture);
            this.lastBugCapture = blob;
            const clipboard = typeof navigator !== 'undefined' ? navigator.clipboard : null;
            if (clipboard && typeof clipboard.writeText === 'function') {
                clipboard.writeText(blob).catch(() => {
                    window.prompt('Copy this bug capture:', blob);
                });
            } else {
                window.prompt('Copy this bug capture:', blob);
            }
            return blob;
        }

        clearStateHistory() {
            this.stateHistory = [];
            if (this.state.activeTab === 'state') {
                this.renderTabContent();
            }
        }
    });



    extendPanel(class extends DjustDebugPanel {
        renderHandlersTab() {
            // Normalize handlers: accept both array and object/dict formats
            let handlers = this.handlers;
            if (handlers && !Array.isArray(handlers) && typeof handlers === 'object') {
                handlers = Object.values(handlers);
            }
            if (!handlers || handlers.length === 0) {
                return '<div class="empty-state">No event handlers detected. Handlers will appear after the view is mounted.</div>';
            }

            return `
                <div class="handlers-list">
                    ${handlers.map((handler) => `
                        <div class="handler-item">
                            <div class="handler-header">
                                <div class="handler-name">${this.escapeHtml(handler.name)}</div>
                                ${handler.decorators && handler.decorators.length > 0 ? `
                                    <div class="handler-decorators">
                                        ${handler.decorators.map((d) => `<span class="decorator">@${this.escapeHtml(d)}</span>`).join(' ')}
                                    </div>
                                ` : ''}
                            </div>
                            <div class="handler-description">${this.escapeHtml(handler.description || 'No description')}</div>
                            <div class="handler-params">
                                ${handler.parameters && handler.parameters.length > 0 ?
                                    handler.parameters.map((param) =>
                                        `<span class="param ${param.required ? 'required' : 'optional'}">
                                            ${this.escapeHtml(param.name)}: ${this.escapeHtml(param.type)}
                                            ${param.default !== null && param.default !== undefined ? ` = ${this.escapeHtml(param.default)}` : ''}
                                        </span>`
                                    ).join(', ') : 'No parameters'}
                            </div>
                            ${handler.source_file ? `
                                <div class="handler-source">
                                    ${this.escapeHtml(handler.source_file)}:${this.escapeHtml(handler.source_line || 0)}
                                </div>
                            ` : ''}
                        </div>
                    `).join('')}
                </div>
            `;
        }
    });



    extendPanel(class extends DjustDebugPanel {
        renderVariablesTab() {
            if (!this.variables) {
                return '<div class="empty-state">No public variables detected. Variables will appear after the view is mounted.</div>';
            }

            const entries = Object.entries(this.variables);
            if (entries.length === 0) {
                return '<div class="empty-state">No public variables detected.</div>';
            }

            // Calculate total size
            const totalSize = entries.reduce((sum, [_, info]) => {
                return sum + (info.size_bytes || 0);
            }, 0);

            // Sort by size (largest first)
            const sortedEntries = entries.sort((a, b) => {
                return (b[1].size_bytes || 0) - (a[1].size_bytes || 0);
            });

            return `
                <div class="variables-container">
                    <div class="variables-summary">
                        <div class="summary-header">
                            <span class="summary-icon">📊</span>
                            <span class="summary-title">Context Variables</span>
                            <span class="summary-count">${entries.length} variable${entries.length === 1 ? '' : 's'}</span>
                        </div>
                        <div class="summary-stats">
                            <div class="summary-stat">
                                <div class="stat-label">Total Size</div>
                                <div class="stat-value">${this.formatBytes(totalSize)}</div>
                            </div>
                            <div class="summary-stat">
                                <div class="stat-label">Largest Variable</div>
                                <div class="stat-value">${sortedEntries[0] ? this.escapeHtml(sortedEntries[0][0]) : 'N/A'}</div>
                            </div>
                        </div>
                    </div>
                    <div class="variables-list">
                        ${sortedEntries.map(([name, info], index) => {
                            const sizeBytes = info.size_bytes || 0;
                            const percentage = totalSize > 0 ? (sizeBytes / totalSize) * 100 : 0;
                            const barClass = percentage > 50 ? 'var-bar-high' : percentage > 25 ? 'var-bar-medium' : 'var-bar-low';

                            return `
                                <div class="variable-item expandable" data-index="${index}">
                                    <div class="variable-header" onclick="window.djustDebugPanel.toggleExpand(this)">
                                        <span class="expand-icon">▶</span>
                                        <span class="variable-name">${this.escapeHtml(name)}</span>
                                        <span class="variable-type">${this.escapeHtml(info.type)}</span>
                                        <span class="variable-size">${this.formatBytes(sizeBytes)}</span>
                                        <span class="variable-percentage">${percentage.toFixed(1)}%</span>
                                    </div>
                                    <div class="variable-bar">
                                        <div class="variable-bar-fill ${barClass}" style="width: ${percentage}%"></div>
                                    </div>
                                    <div class="variable-details" style="display: none;">
                                        <div class="variable-section">
                                            <div class="variable-section-title">Value Preview</div>
                                            <pre class="variable-value">${this.escapeHtml(info.value)}</pre>
                                        </div>
                                        <div class="variable-section">
                                            <div class="variable-section-title">Stats</div>
                                            <div class="variable-stats">
                                                <div class="variable-stat">Type: <strong>${this.escapeHtml(info.type)}</strong></div>
                                                <div class="variable-stat">Size: <strong>${this.formatBytes(sizeBytes)}</strong></div>
                                                <div class="variable-stat">% of Total: <strong>${percentage.toFixed(2)}%</strong></div>
                                            </div>
                                        </div>
                                    </div>
                                </div>
                            `;
                        }).join('')}
                    </div>
                </div>
            `;
        }

        // Event capture methods
    });


    extendPanel(class extends DjustDebugPanel {
        captureEvent(event) {
            this.eventHistory.unshift({
                ...event,
                timestamp: Date.now()
            });

            if (this.eventHistory.length > this.config.maxHistory) {
                this.eventHistory.pop();
            }

            // Update counter
            this.updateCounter('event-count', this.eventHistory.length);

            // Show activity
            this.showActivity();

            // If error, update badge
            if (event.error) {
                this.errorCount++;
                this.updateErrorBadge();
            }

            // Update content if events tab is active
            if (this.state.activeTab === 'events') {
                this.renderTabContent();
            }
        }

        capturePatch(patch) {
            this.patchHistory.unshift({
                ...patch,
                timestamp: Date.now()
            });

            if (this.patchHistory.length > this.config.maxPatchHistory) {
                this.patchHistory.pop();
            }

            this.updateCounter('patch-count', this.patchHistory.length);
            this.showActivity();
        }

        captureNetworkMessage(message) {
            this.networkHistory.unshift({
                ...message,
                timestamp: Date.now()
            });

            if (this.networkHistory.length > this.config.maxHistory) {
                this.networkHistory.pop();
            }

            // Update content if network tab is active
            if (this.state.activeTab === 'network') {
                this.renderTabContent();
            }
        }

        // Public methods for client-dev.js integration
        logEvent(eventName, params, result, duration = 0, elementInfo = null) {
            const event = {
                name: eventName,
                params: params,
                timestamp: Date.now(),
                duration: duration,
                error: null,
                result: null,
                element: elementInfo
            };

            // Check if result contains an error
            if (result && typeof result === 'object' && result.type === 'error') {
                event.error = result.error;
            } else {
                event.result = result;
            }

            this.eventHistory.unshift(event);

            // Capture state after event (if variables available)
            // This provides state timeline tracking tied to events
            if (this.variables && !event.error) {
                this.captureState('event', eventName, this.variables);
            }

            // Update error count
            if (event.error) {
                this.errorCount++;
                this.updateErrorBadge();
            }

            // Limit history
            if (this.eventHistory.length > this.config.maxHistory) {
                this.eventHistory.pop();
            }

            // Update UI if events tab is active
            if (this.state.activeTab === 'events') {
                this.renderTabContent();
            }

            this.showActivity();
        }

        logPatches(patches, duration = 0, performance = null) {
            // Handle timing object with server and client breakdown
            let timing = {};
            let totalDuration = 0;

            if (typeof duration === 'object') {
                timing = duration;
                // Calculate total including server and client time
                totalDuration = (timing.total || 0) + (timing.client || 0);
            } else {
                // Legacy: just client duration
                timing = { client: duration };
                totalDuration = duration;
            }

            const patchEntry = {
                timestamp: Date.now(),
                count: patches.length,
                performance: performance,  // Store comprehensive performance data
                patches: patches,
                timing: timing,
                totalDuration: totalDuration
            };

            this.patchHistory.unshift(patchEntry);

            // Update warning count
            if (performance && performance.timing) {
                const warnings = [];
                this.collectWarningsFromNode(performance.timing, warnings, 0);
                if (warnings.length > 0) {
                    this.warningCount += warnings.length;
                    this.updateCounter('warning-count', this.warningCount);
                }
            }

            // Track memory and context metrics
            this.trackMetrics(performance);

            // Limit history
            if (this.patchHistory.length > (this.config.maxPatchHistory || 50)) {
                this.patchHistory.pop();
            }

            // Update counter
            this.updateCounter('patches', this.patchHistory.length);

            // Update UI if patches tab is active
            if (this.state.activeTab === 'patches') {
                this.renderTabContent();
            }

            this.showActivity();
        }

        logNetwork(message, type = 'unknown') {
            this.captureNetworkMessage({
                ...message,
                _type: type
            });

            // Update counter
            this.updateCounter('network', this.networkHistory.length);

            this.showActivity();
        }

        // Hook into LiveView
    });


    extendPanel(class extends DjustDebugPanel {
        hookIntoLiveView() {
            // Intercept WebSocket messages
            if (window.WebSocket) {
                const originalSend = WebSocket.prototype.send;
                const self = this;

                WebSocket.prototype.send = function(data) {
                    const payload = self.parsePayload(data);

                    self.captureNetworkMessage({
                        direction: 'sent',
                        type: self.detectMessageType(data),
                        size: new Blob([data]).size,
                        payload: payload
                    });

                    // Capture events from sent messages
                    if (payload && payload.type === 'event') {
                        self._pendingEvents = self._pendingEvents || {};
                        const eventKey = (payload.event || payload.handler) + '_' + Date.now();
                        // eslint-disable-next-line security/detect-object-injection
                        self._pendingEvents[eventKey] = {
                            handler: payload.event || payload.handler,
                            params: payload.params || payload.data || {},
                            startTime: performance.now()
                        };
                    }

                    return originalSend.call(this, data);
                };

                // Also hook into message receive via addEventListener
                const originalAddEventListener = WebSocket.prototype.addEventListener;
                WebSocket.prototype.addEventListener = function(type, listener) {
                    if (type === 'message') {
                        const wrappedListener = function(event) {
                            self._handleReceivedMessage(event);
                            return listener.call(this, event);
                        };
                        return originalAddEventListener.call(this, type, wrappedListener);
                    }
                    return originalAddEventListener.call(this, type, listener);
                };

                // Hook into onmessage property setter to capture messages
                // assigned via ws.onmessage = handler (bypasses addEventListener)
                const onmessageDescriptor = Object.getOwnPropertyDescriptor(WebSocket.prototype, 'onmessage');
                if (onmessageDescriptor) {
                    Object.defineProperty(WebSocket.prototype, 'onmessage', {
                        set(handler) {
                            if (typeof handler !== 'function') {
                                return onmessageDescriptor.set.call(this, handler);
                            }
                            const wrappedHandler = function(event) {
                                self._handleReceivedMessage(event);
                                return handler.call(this, event);
                            };
                            onmessageDescriptor.set.call(this, wrappedHandler);
                        },
                        get() {
                            return onmessageDescriptor.get.call(this);
                        },
                        configurable: true
                    });
                }
            }

            // Initialize pending events tracker for matching sent events to responses
            this._pendingEvents = {};

            // Also hook into any existing WebSocket instance
            this._hookExistingWebSocket();
        }

        _hookExistingWebSocket() {
            const lv = window.djust && window.djust.liveViewInstance;
            const ws = lv && lv.ws;
            if (!ws || ws._djustDebugHooked) return;

            const self = this;
            const originalSend = ws.send.bind(ws);
            ws.send = function(data) {
                const payload = self.parsePayload(data);
                self.captureNetworkMessage({
                    direction: 'sent',
                    type: self.detectMessageType(data),
                    size: typeof data === 'string' ? data.length : 0,
                    payload: payload
                });
                return originalSend(data);
            };

            // Hook the existing onmessage handler by reassigning it through our
            // patched WebSocket.prototype.onmessage setter. This causes the setter
            // to wrap the handler with _handleReceivedMessage so future received
            // messages are captured.
            //
            // We MUST NOT call native WebSocket/EventTarget functions via .call()
            // from external code — V8 throws "Illegal invocation" because native
            // bindings only pass their brand check when invoked through property
            // access/assignment, not through explicit Function.prototype.call().
            // Property access (ws.onmessage) triggers the patched getter which
            // itself calls the native getter internally — that works because it's
            // within the getter body where V8 has already validated the receiver.
            const currentOnmessage = ws.onmessage;
            if (currentOnmessage) {
                ws.onmessage = currentOnmessage;
            }

            ws._djustDebugHooked = true;
        }

        _handleReceivedMessage(event) {
            const payload = this.parsePayload(event.data);

            this.captureNetworkMessage({
                direction: 'received',
                type: this.detectMessageType(event.data),
                size: new Blob([event.data]).size,
                payload: payload
            });

            // Process debug information if present
            if (payload && payload._debug) {
                this.processDebugInfo(payload._debug);
            }

            // Match response to pending events and capture completed event
            if (payload && this._pendingEvents) {
                // An answer to an event names its request (#3658).
                const isEventResponse = (payload.type === 'render' && payload.ref != null) || payload.type === 'error';
                if (isEventResponse) {
                    // Find the most recent pending event (FIFO)
                    const keys = Object.keys(this._pendingEvents);
                    if (keys.length > 0) {
                        const key = keys[0];
                        // eslint-disable-next-line security/detect-object-injection
                        const pending = this._pendingEvents[key];
                        // eslint-disable-next-line security/detect-object-injection
                        delete this._pendingEvents[key];

                        this.captureEvent({
                            type: 'event',
                            handler: pending.handler,
                            params: pending.params,
                            duration: performance.now() - pending.startTime,
                            error: payload.type === 'error' ? (payload.error || 'Server error') : null
                        });
                    }
                }
            }
        }

        // Process debug information from server
        processDebugInfo(debugInfo) {
            if (!debugInfo) return;

            // Update handlers
            if (debugInfo.handlers) {
                this.handlers = debugInfo.handlers;
                if (this.state.activeTab === 'handlers') {
                    this.renderTabContent();
                }
            }

            // Update components
            if (debugInfo.components) {
                this.components = debugInfo.components;
                if (this.state.activeTab === 'components') {
                    this.renderTabContent();
                }
            }

            // Update state sizes on DJUST_DEBUG_INFO for the state tab
            if (debugInfo.state_sizes && window.DJUST_DEBUG_INFO) {
                window.DJUST_DEBUG_INFO.state_sizes = debugInfo.state_sizes;
                if (this.state.activeTab === 'state') {
                    this.renderTabContent();
                }
            }

            // Update variables and capture state change
            if (debugInfo.variables) {
                const isMount = this.stateHistory.length === 0 || debugInfo._isMounted;
                const trigger = isMount ? 'mount' : 'update';
                const eventName = debugInfo._eventName || null;

                // Capture state before updating variables
                this.captureState(trigger, eventName, debugInfo.variables, debugInfo.patches);

                this.variables = debugInfo.variables;
                if (this.state.activeTab === 'variables') {
                    this.renderTabContent();
                }
            }

            // Update patch history
            if (debugInfo.patches && debugInfo.patches.length > 0) {
                this.patchHistory.unshift({
                    patches: debugInfo.patches,
                    count: debugInfo.patches.length,
                    timestamp: Date.now(),
                    performance: debugInfo.performance || null,
                });
                if (this.patchHistory.length > (this.config.maxPatchHistory || 50)) {
                    this.patchHistory.pop();
                }
                if (this.state.activeTab === 'patches') {
                    this.renderTabContent();
                }
            }

            // Capture per-turn phase timing flamebar data (#4521)
            if (debugInfo.turn_timing && typeof this.captureTurnTiming === 'function') {
                this.captureTurnTiming(debugInfo.turn_timing);
            }

            // Update performance metrics
            if (debugInfo.performance) {
                this.performance = debugInfo.performance;
                // Update footer stats
                this.updateStats(debugInfo.performance);
            }

            // Update view info
            if (debugInfo.view_name) {
                this.viewInfo = {
                    name: debugInfo.view_name,
                    module: debugInfo.view_module
                };
            }
        }

        updateStats(performance) {
            const footer = this.panel.querySelector('.djust-panel-footer');
            if (!footer) return;

            const stats = footer.querySelector('.djust-stats');
            if (stats && performance) {
                const metrics = [
                    ['Events', performance.event_count || 0],
                    ['Patches', performance.patch_count || 0],
                    ['Renders', performance.render_count || 0],
                    ['Render Time', performance.render_time ? performance.render_time.toFixed(2) + 'ms' : 'N/A'],
                ];
                stats.innerHTML = ''; // clear only once, with no interpolation
                for (const [label, value] of metrics) {
                    const div = document.createElement('div');
                    div.className = 'djust-stat';
                    div.textContent = label + ':';
                    const span = document.createElement('span');
                    span.textContent = value;
                    div.appendChild(span);
                    stats.appendChild(div);
                }
            }
        }

        // Utility methods
        showActivity() {
            this.button.classList.add('active');
            setTimeout(() => this.button.classList.remove('active'), 500);
        }

        updateErrorBadge() {
            const badge = this.button.querySelector('.error-badge');
            if (this.errorCount > 0) {
                badge.textContent = this.errorCount > 99 ? '99+' : this.errorCount;
                badge.style.display = 'block';
                this.button.classList.add('error');
            } else {
                badge.style.display = 'none';
                this.button.classList.remove('error');
            }

            this.updateCounter('error-count', this.errorCount);
        }

        updateCounter(id, count) {
            const counter = document.getElementById(id);
            if (counter) {
                counter.textContent = count;
            }
        }

        detectMessageType(data) {
            try {
                const parsed = JSON.parse(data);
                return parsed.type || 'unknown';
            } catch {
                return 'binary';
            }
        }

        parsePayload(data) {
            try {
                return JSON.parse(data);
            } catch {
                return data;
            }
        }
    });



    extendPanel(class extends DjustDebugPanel {
        trackMetrics(performance) {
            if (!performance) return;

            const metrics = {
                timestamp: Date.now(),
                memory_mb: null,
                context_bytes: null
            };

            // Extract memory usage from timing tree
            if (performance.timing && performance.timing.metadata && performance.timing.metadata.memory) {
                metrics.memory_mb = performance.timing.metadata.memory.current_mb;
            }

            // Extract context size
            if (performance.context_size_bytes) {
                metrics.context_bytes = performance.context_size_bytes;
                this.totalContextSize += performance.context_size_bytes;
                this.contextSizeCount++;
            }

            // Add to history
            if (metrics.memory_mb !== null || metrics.context_bytes !== null) {
                this.memoryHistory.unshift(metrics);

                // Limit history
                if (this.memoryHistory.length > this.maxMemoryHistoryLength) {
                    this.memoryHistory.pop();
                }
            }
        }

        renderPerformanceMetrics() {
            if (this.memoryHistory.length === 0 && this.networkHistory.length === 0) {
                return '';
            }

            // Calculate stats
            const memoryStats = this.calculateMemoryStats();
            const contextStats = this.calculateContextStats();
            const networkStats = this.calculateNetworkStats();

            return `
                <div class="performance-metrics">
                    <div class="metrics-header">
                        <span class="metrics-icon">📊</span>
                        <span class="metrics-title">Performance Metrics</span>
                    </div>
                    <div class="metrics-grid">
                        ${memoryStats.hasData ? `
                            <div class="metric-card">
                                <div class="metric-label">Memory Usage</div>
                                <div class="metric-value">${memoryStats.current.toFixed(1)} MB</div>
                                <div class="metric-sparkline">${this.renderMemorySparkline()}</div>
                                <div class="metric-details">
                                    Peak: ${memoryStats.peak.toFixed(1)} MB
                                    · Avg: ${memoryStats.average.toFixed(1)} MB
                                </div>
                            </div>
                        ` : ''}
                        ${contextStats.hasData ? `
                            <div class="metric-card">
                                <div class="metric-label">Context Size</div>
                                <div class="metric-value">${this.formatBytes(contextStats.current)}</div>
                                <div class="metric-chart">${this.renderContextBar(contextStats.current, contextStats.max)}</div>
                                <div class="metric-details">
                                    Max: ${this.formatBytes(contextStats.max)}
                                    · Avg: ${this.formatBytes(contextStats.average)}
                                </div>
                            </div>
                        ` : ''}
                        ${networkStats.hasData ? `
                            <div class="metric-card">
                                <div class="metric-label">WebSocket Traffic</div>
                                <div class="metric-value">${this.formatBytes(networkStats.totalBytes)}</div>
                                <div class="metric-details">
                                    ↑ Sent: ${this.formatBytes(networkStats.sentBytes)}
                                    · ↓ Received: ${this.formatBytes(networkStats.receivedBytes)}
                                </div>
                                <div class="metric-details">
                                    Messages: ${networkStats.totalMessages}
                                    · Avg: ${this.formatBytes(networkStats.avgMessageSize)}
                                </div>
                            </div>
                        ` : ''}
                        <div class="metric-card">
                            <div class="metric-label">Patch Performance</div>
                            <div class="metric-value">${this.patchHistory.length} patches</div>
                            <div class="metric-details">
                                Avg time: ${this.calculateAvgPatchTime().toFixed(1)}ms
                                · Warnings: ${this.warningCount}
                            </div>
                        </div>
                    </div>
                </div>
            `;
        }

        calculateMemoryStats() {
            const memoryData = this.memoryHistory
                .map((m) => m.memory_mb)
                .filter((m) => m !== null);

            if (memoryData.length === 0) {
                return { hasData: false };
            }

            return {
                hasData: true,
                current: memoryData[0] || 0,
                peak: Math.max(...memoryData),
                average: memoryData.reduce((a, b) => a + b, 0) / memoryData.length
            };
        }

        calculateContextStats() {
            const contextData = this.memoryHistory
                .map((m) => m.context_bytes)
                .filter((c) => c !== null);

            if (contextData.length === 0) {
                return { hasData: false };
            }

            return {
                hasData: true,
                current: contextData[0] || 0,
                max: Math.max(...contextData),
                average: this.totalContextSize / this.contextSizeCount
            };
        }

        calculateNetworkStats() {
            if (this.networkHistory.length === 0) {
                return { hasData: false };
            }

            let sentBytes = 0;
            let receivedBytes = 0;
            const totalMessages = this.networkHistory.length;

            this.networkHistory.forEach((msg) => {
                if (msg.direction === 'sent') {
                    sentBytes += msg.size || 0;
                } else {
                    receivedBytes += msg.size || 0;
                }
            });

            const totalBytes = sentBytes + receivedBytes;
            const avgMessageSize = totalBytes / totalMessages;

            return {
                hasData: true,
                totalBytes,
                sentBytes,
                receivedBytes,
                totalMessages,
                avgMessageSize
            };
        }

        calculateAvgPatchTime() {
            if (this.patchHistory.length === 0) return 0;

            const total = this.patchHistory.reduce((sum, entry) => {
                return sum + (entry.totalDuration || 0);
            }, 0);

            return total / this.patchHistory.length;
        }

        renderMemorySparkline() {
            const memoryData = this.memoryHistory
                .map((m) => m.memory_mb)
                .filter((m) => m !== null)
                .slice(0, 20)  // Last 20 data points
                .reverse();     // Oldest to newest

            if (memoryData.length < 2) {
                return '<div class="sparkline-empty">Not enough data</div>';
            }

            const max = Math.max(...memoryData);
            const min = Math.min(...memoryData);
            const range = max - min || 1;

            // Create simple SVG sparkline
            const width = 100;
            const height = 20;
            const step = width / (memoryData.length - 1);

            const points = memoryData.map((value, index) => {
                const x = index * step;
                const y = height - ((value - min) / range) * height;
                return `${x},${y}`;
            }).join(' ');

            return `
                <svg width="${width}" height="${height}" class="sparkline-svg">
                    <polyline
                        points="${points}"
                        fill="none"
                        stroke="#60a5fa"
                        stroke-width="1.5"
                    />
                </svg>
            `;
        }

        renderContextBar(current, max) {
            const percentage = max > 0 ? (current / max) * 100 : 0;
            const colorClass = percentage > 80 ? 'bar-high' : percentage > 50 ? 'bar-medium' : 'bar-low';

            return `
                <div class="metric-bar">
                    <div class="metric-bar-fill ${colorClass}" style="width: ${percentage}%"></div>
                </div>
            `;
        }
    });



    extendPanel(class extends DjustDebugPanel {
        collectRecentWarnings() {
            const warnings = [];
            const recentPatches = this.patchHistory.slice(0, 10); // Last 10 patches

            recentPatches.forEach((entry, entryIdx) => {
                if (entry.performance && entry.performance.timing) {
                    this.collectWarningsFromNode(entry.performance.timing, warnings, entryIdx);
                }
            });

            return warnings;
        }

        collectWarningsFromNode(node, warnings, entryIdx) {
            if (node.warnings && node.warnings.length > 0) {
                node.warnings.forEach((warning) => {
                    warnings.push({
                        ...warning,
                        node: node.name,
                        entryIdx: entryIdx,
                        // eslint-disable-next-line security/detect-object-injection
                        timestamp: this.patchHistory[entryIdx].timestamp
                    });
                });
            }

            if (node.children) {
                node.children.forEach((child) => {
                    this.collectWarningsFromNode(child, warnings, entryIdx);
                });
            }
        }

        renderWarningsSummary(warnings) {
            // Group warnings by type
            const grouped = {};
            warnings.forEach((w) => {
                const type = w.type || 'unknown';
                // eslint-disable-next-line security/detect-object-injection
                if (!grouped[type]) {
                    // eslint-disable-next-line security/detect-object-injection
                    grouped[type] = [];
                }
                // eslint-disable-next-line security/detect-object-injection
                grouped[type].push(w);
            });

            return `
                <div class="warnings-summary">
                    <div class="warnings-header">
                        <span class="warnings-icon">⚠️</span>
                        <span class="warnings-title">Performance Warnings</span>
                        <span class="warnings-count">${warnings.length} issue${warnings.length === 1 ? '' : 's'}</span>
                    </div>
                    <div class="warnings-list">
                        ${Object.entries(grouped).map(([type, items]) => `
                            <div class="warning-group">
                                <div class="warning-type-header">
                                    ${this.getWarningIcon(type)}
                                    <span class="warning-type-name">${this.formatWarningType(type)}</span>
                                    <span class="warning-type-count">${items.length}</span>
                                </div>
                                ${items.slice(0, 3).map((warning) => `
                                    <div class="warning-item ${this.getWarningSeverity(type)}">
                                        <div class="warning-message">${this.escapeHtml(warning.message)}</div>
                                        ${warning.node ? `<div class="warning-source">in ${this.escapeHtml(warning.node)}</div>` : ''}
                                        ${this.renderWarningDetails(warning)}
                                    </div>
                                `).join('')}
                                ${items.length > 3 ? `
                                    <div class="warning-more">+ ${items.length - 3} more ${this.formatWarningType(type)} warnings</div>
                                ` : ''}
                            </div>
                        `).join('')}
                    </div>
                </div>
            `;
        }

        getWarningIcon(type) {
            const icons = {
                'n_plus_one': '🔄',
                'slow_queries': '🐌',
                'slow_handler': '⏱️',
                'slow_template': '📄',
                'excessive_patches': '📦',
                'memory_usage': '💾',
                'missing_limit': '⚡'
            };
            // eslint-disable-next-line security/detect-object-injection
            return icons[type] || '⚠️';
        }

        formatWarningType(type) {
            const names = {
                'n_plus_one': 'N+1 Queries',
                'slow_queries': 'Slow Queries',
                'slow_handler': 'Slow Handlers',
                'slow_template': 'Slow Templates',
                'excessive_patches': 'Excessive Patches',
                'memory_usage': 'Memory Issues',
                'missing_limit': 'Missing LIMIT Clauses'
            };
            // Returns HTML-safe text (callers interpolate it into markup).
            // eslint-disable-next-line security/detect-object-injection
            return this.escapeHtml(names[type] || String(type).replace(/_/g, ' ').replace(/\b\w/g, l => l.toUpperCase()));
        }

        getWarningSeverity(type) {
            const severity = {
                'n_plus_one': 'severity-high',
                'slow_queries': 'severity-high',
                'slow_handler': 'severity-medium',
                'slow_template': 'severity-medium',
                'excessive_patches': 'severity-low',
                'memory_usage': 'severity-high',
                'missing_limit': 'severity-medium'
            };
            // eslint-disable-next-line security/detect-object-injection
            return severity[type] || 'severity-low';
        }

        renderWarningDetails(warning) {
            const details = [];

            if (warning.query_count) {
                details.push(`<span class="warning-detail">Queries: ${this.escapeHtml(warning.query_count)}</span>`);
            }

            if (warning.patch_count) {
                details.push(`<span class="warning-detail">Patches: ${this.escapeHtml(warning.patch_count)}</span>`);
            }

            if (warning.threshold) {
                details.push(`<span class="warning-detail">Threshold: ${this.escapeHtml(warning.threshold)}ms</span>`);
            }

            // Handle legacy single recommendation
            if (warning.recommendation) {
                details.push(`<span class="warning-recommendation">💡 ${this.escapeHtml(warning.recommendation)}</span>`);
            }

            // Handle new recommendations array with detailed info
            if (warning.recommendations && Array.isArray(warning.recommendations)) {
                details.push(this.renderRecommendationsList(warning.recommendations));
            }

            // Add docs link if available
            if (warning.docs_url) {
                details.push(`<a href="${this.safeHref(warning.docs_url)}" target="_blank" rel="noopener noreferrer" class="warning-docs-link">📖 View documentation</a>`);
            }

            return details.length > 0 ? `<div class="warning-details">${details.join('')}</div>` : '';
        }

        renderRecommendationsList(recommendations) {
            if (!recommendations || recommendations.length === 0) {
                return '';
            }

            const sortedRecs = [...recommendations].sort((a, b) => {
                const priorityOrder = { high: 0, medium: 1, low: 2 };
                return (priorityOrder[a.priority] ?? 2) - (priorityOrder[b.priority] ?? 2);
            });

            let html = '<div class="recommendations-list">';
            html += '<div class="recommendations-header">💡 Recommendations:</div>';

            sortedRecs.forEach((rec, idx) => {
                const priorityClass = `priority-${this.escapeHtml(rec.priority || 'medium')}`;
                html += `<div class="recommendation-item ${priorityClass}">`;
                html += `<div class="recommendation-title">${idx + 1}. ${this.escapeHtml(rec.title || 'Suggestion')}</div>`;

                if (rec.description) {
                    html += `<div class="recommendation-description">${this.escapeHtml(rec.description)}</div>`;
                }

                if (rec.code_example) {
                    html += `<div class="recommendation-code"><code>${this.escapeHtml(rec.code_example)}</code></div>`;
                }

                html += '</div>';
            });

            html += '</div>';
            return html;
        }
    });



    extendPanel(class extends DjustDebugPanel {
        renderPerformanceTree(performance) {
            if (!performance || !performance.timing) {
                return '';
            }

            const renderNode = (node, depth = 0) => {
                const isLast = false; // Can be enhanced to track last child
                const prefix = depth === 0 ? '' : isLast ? '└─ ' : '├─ ';

                let html = '<div class="timing-node" style="margin-left: ' + (depth * 20) + 'px;">';

                // Node header with timing
                html += '<div class="timing-node-header">';
                html += '<span class="timing-node-prefix">' + prefix + '</span>';
                html += '<span class="timing-node-name">' + this.escapeHtml(node.name) + '</span>';

                if (node.duration_ms) {
                    let colorClass = 'timing-fast';
                    if (node.duration_ms > 100) colorClass = 'timing-slow';
                    else if (node.duration_ms > 50) colorClass = 'timing-medium';

                    html += '<span class="timing-duration ' + colorClass + '">' +
                            node.duration_ms.toFixed(1) + 'ms</span>';
                }

                // Add warnings if present
                if (node.warnings && node.warnings.length > 0) {
                    html += '<span class="timing-warning-icon" title="Click to see warnings">⚠️</span>';
                }

                html += '</div>';

                // Render warnings details if present
                if (node.warnings && node.warnings.length > 0) {
                    html += '<div class="timing-warnings-details">';
                    node.warnings.forEach((warning) => {
                        const severityClass = this.getWarningSeverity(warning.type || 'unknown');
                        html += '<div class="timing-warning-item ' + this.escapeHtml(severityClass) + '">';
                        html += '<div class="timing-warning-header">';
                        html += '<span class="timing-warning-type">' + this.getWarningIcon(warning.type) + ' ';
                        html += this.formatWarningType(warning.type) + '</span>';
                        html += '</div>';
                        html += '<div class="timing-warning-message">' + this.escapeHtml(warning.message) + '</div>';

                        // Handle legacy single recommendation
                        if (warning.recommendation) {
                            html += '<div class="timing-warning-recommendation">💡 ' + this.escapeHtml(warning.recommendation) + '</div>';
                        }

                        // Handle new recommendations array with detailed info
                        if (warning.recommendations && Array.isArray(warning.recommendations)) {
                            html += this.renderRecommendationsList(warning.recommendations);
                        }

                        // Add docs link if available
                        if (warning.docs_url) {
                            html += '<a href="' + this.safeHref(warning.docs_url) + '" target="_blank" rel="noopener noreferrer" class="timing-warning-docs-link">📖 View documentation</a>';
                        }

                        html += '</div>';
                    });
                    html += '</div>';
                }

                // Metadata (queries, memory, etc.)
                if (node.metadata) {
                    if (node.metadata.query_count) {
                        html += '<div class="timing-metadata">';
                        html += '<span class="metadata-label">Queries:</span> ';
                        html += '<span class="metadata-value">' + this.escapeHtml(node.metadata.query_count) + '</span>';
                        html += ' <span class="metadata-detail">(' +
                                (node.metadata.query_time_ms || 0).toFixed(1) + 'ms)</span>';
                        html += '</div>';
                    }

                    if (node.metadata.memory) {
                        const mem = node.metadata.memory;
                        html += '<div class="timing-metadata">';
                        html += '<span class="metadata-label">Memory:</span> ';
                        html += '<span class="metadata-value">+' + this.escapeHtml(mem.delta_mb) + 'MB</span>';
                        html += '</div>';
                    }
                }

                // Render children
                if (node.children && node.children.length > 0) {
                    html += '<div class="timing-children">';
                    node.children.forEach((child) => {
                        html += renderNode(child, depth + 1);
                    });
                    html += '</div>';
                }

                html += '</div>';
                return html;
            };

            return '<div class="performance-tree">' + renderNode(performance.timing) + '</div>';
        }

        formatTime(timestamp) {
            const date = new Date(timestamp);
            return date.toLocaleTimeString('en-US', {
                hour12: false,
                hour: '2-digit',
                minute: '2-digit',
                second: '2-digit',
                fractionalSecondDigits: 3
            });
        }

        escapeHtml(str) {
            if (str === null || str === undefined) return '';
            // Escapes & < > " ' so the result is safe in both text and
            // quoted-attribute positions. Always pass RAW values: escaping an
            // already-escaped string would double-escape it.
            return String(str)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
        }

        // Escaped URL for an href attribute; anything that is not http(s) or a
        // relative URL (e.g. javascript:) is replaced with '#'.
        safeHref(url) {
            const u = String(url == null ? '' : url).trim();
            if (/^(https?:\/\/|\/|#|\.)/i.test(u)) return this.escapeHtml(u);
            return '#';
        }

        renderElementBadge(element) {
            if (!element) return '';

            let label = `<${element.tagName}>`;
            if (element.id) {
                label = `#${element.id}`;
            } else if (element.className) {
                // Get first class name
                const firstClass = String(element.className).split(' ')[0];
                label = `.${firstClass}`;
            }

            const tooltip = [];
            tooltip.push(`<${element.tagName}>`);
            if (element.id) tooltip.push(`id="${element.id}"`);
            if (element.className) tooltip.push(`class="${element.className}"`);
            if (element.text) tooltip.push(`text="${String(element.text).substring(0, 30)}..."`);

            // Values above are raw; escape once, at the sink (title is an attribute).
            return `<span class="element-badge" title="${this.escapeHtml(tooltip.join(' '))}">${this.escapeHtml(label)}</span>`;
        }

        renderTimingBadges(timing) {
            if (!timing) return '';

            const badges = [];

            // Server handler time
            if (timing.handler !== undefined) {
                badges.push(`<span class="timing-badge server-handler" title="Python handler execution">Handler: ${timing.handler.toFixed(1)}ms</span>`);
            }

            // Server render time
            if (timing.render !== undefined) {
                badges.push(`<span class="timing-badge server-render" title="Rust VDOM render">Render: ${timing.render.toFixed(1)}ms</span>`);
            }

            // Server total time
            if (timing.total !== undefined) {
                badges.push(`<span class="timing-badge server-total" title="Total server processing">Server: ${timing.total.toFixed(1)}ms</span>`);
            }

            // Client DOM apply time
            if (timing.client !== undefined) {
                badges.push(`<span class="timing-badge client-apply" title="Client DOM patching">DOM: ${timing.client.toFixed(1)}ms</span>`);
            }

            // Calculate and show round-trip time if we have both server and client
            if (timing.total !== undefined && timing.client !== undefined) {
                const roundTrip = timing.total + timing.client;
                badges.push(`<span class="timing-badge round-trip" title="Total round-trip time">Total: ${roundTrip.toFixed(1)}ms</span>`);
            }

            return badges.join('');
        }

        formatBytes(bytes) {
            if (bytes === null || bytes === undefined) return 'N/A';
            if (bytes < 1024) return `${bytes}B`;
            if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)}KB`;
            return `${(bytes / (1024 * 1024)).toFixed(1)}MB`;
        }

        toggleExpand(headerElement) {
            const item = headerElement.parentElement;
            const details = item.querySelector('.event-details, .patch-details, .network-details, .variable-details');
            const icon = headerElement.querySelector('.expand-icon');

            if (!details) return;

            if (details.style.display === 'none') {
                details.style.display = 'block';
                icon.textContent = '▼';
                item.classList.add('expanded');
            } else {
                details.style.display = 'none';
                icon.textContent = '▶';
                item.classList.remove('expanded');
            }
        }

        // Panel control methods
    });



    extendPanel(class extends DjustDebugPanel {
        /**
         * Debug Warning Interceptor
         *
         * When DEBUG_MODE is true, intercepts console.warn calls matching
         * [LiveView] prefix and surfaces them in the debug panel.
         */
        _initWarningInterceptor() {
            if (!window.DEBUG_MODE) return;

            const panel = this;
            const originalWarn = console.warn;

            console.warn = function(...args) {
                originalWarn.apply(console, args);

                // Check if this is a LiveView warning
                const msg = args.length > 0 ? String(args[0]) : '';
                if (msg.indexOf('[LiveView]') === 0) {
                    panel.warningCount++;
                    panel.updateCounter('warning-count', panel.warningCount);
                    panel._updateWarningBadge();

                    // Auto-open on first error if configured
                    if (panel.warningCount === 1 && panel._shouldAutoOpen()) {
                        panel.open();
                    }
                }
            };
        }

        _shouldAutoOpen() {
            // DJUST_CONFIG["debug_auto_open_on_error"] in the Django settings
            const cfg = (window.DJUST_DEBUG_INFO && window.DJUST_DEBUG_INFO.config) || {};
            return cfg.autoOpenOnError === true;
        }

        _updateWarningBadge() {
            if (!this.button) return;
            let badge = this.button.querySelector('.warning-badge');
            if (!badge) {
                badge = document.createElement('span');
                badge.className = 'warning-badge';
                badge.setAttribute('style',
                    'position: absolute; top: -2px; left: -2px; ' +
                    'background: #f59e0b; color: #000; font-size: 10px; ' +
                    'font-weight: bold; border-radius: 50%; width: 18px; ' +
                    'height: 18px; display: flex; align-items: center; ' +
                    'justify-content: center; pointer-events: none;'
                );
                this.button.appendChild(badge);
            }
            if (this.warningCount > 0) {
                badge.textContent = this.warningCount > 99 ? '99+' : this.warningCount;
                badge.style.display = 'flex';
            } else {
                badge.style.display = 'none';
            }
        }
    });



    extendPanel(class extends DjustDebugPanel {
        /**
         * Latency Simulator
         *
         * Adds a latency control strip to the debug panel for simulating
         * network delay on WebSocket send/receive. DEBUG_MODE only.
         */

        _initLatencySim() {
            if (!window.DEBUG_MODE) return;

            // Ensure djust namespace
            if (!window.djust) window.djust = {};

            // Load persisted latency settings
            const stored = localStorage.getItem('djust_debug_latency');
            if (stored) {
                try {
                    const cfg = JSON.parse(stored);
                    window.djust._simulatedLatency = cfg.latency || 0;
                    window.djust._simulatedJitter = cfg.jitter || 0;
                } catch (_e) {
                    window.djust._simulatedLatency = 0;
                    window.djust._simulatedJitter = 0;
                }
            } else {
                window.djust._simulatedLatency = 0;
                window.djust._simulatedJitter = 0;
            }

            this._updateLatencyBadge();
        }

        _setLatency(ms, jitter) {
            if (!window.djust) window.djust = {};
            window.djust._simulatedLatency = Math.max(0, Number(ms) || 0);
            if (jitter !== undefined) {
                window.djust._simulatedJitter = Math.max(0, Math.min(1, Number(jitter) || 0));
            }

            // Persist to localStorage
            localStorage.setItem('djust_debug_latency', JSON.stringify({
                latency: window.djust._simulatedLatency,
                jitter: window.djust._simulatedJitter
            }));

            this._updateLatencyBadge();

            // Re-render controls if panel is open
            if (this.state.isOpen) {
                this.renderTabContent();
            }
        }

        _updateLatencyBadge() {
            if (!this.button) return;
            let badge = this.button.querySelector('.latency-badge');
            const latency = (window.djust && window.djust._simulatedLatency) || 0;

            if (latency > 0) {
                if (!badge) {
                    badge = document.createElement('span');
                    badge.className = 'latency-badge';
                    badge.setAttribute('style',
                        'position: absolute; bottom: -4px; left: 50%; transform: translateX(-50%); ' +
                        'background: #f59e0b; color: #000; font-size: 9px; font-weight: bold; ' +
                        'border-radius: 8px; padding: 1px 5px; pointer-events: none; ' +
                        'white-space: nowrap;'
                    );
                    this.button.appendChild(badge);
                }
                badge.textContent = '~' + latency + 'ms';
                badge.style.display = 'block';
            } else if (badge) {
                badge.style.display = 'none';
            }
        }

        renderLatencyControls() {
            const latency = (window.djust && window.djust._simulatedLatency) || 0;
            const jitterPct = Math.round(((window.djust && window.djust._simulatedJitter) || 0) * 100);
            const presets = [0, 50, 100, 200, 500];

            return `
                <div class="latency-controls" style="padding: 8px 12px; background: #1e293b; border-bottom: 1px solid #334155; display: flex; align-items: center; gap: 8px; font-size: 12px;">
                    <span style="color: #94a3b8; font-weight: 600;">Latency</span>
                    ${presets.map(ms => `
                        <button onclick="window.djustDebugPanel._setLatency(${ms})"
                            style="padding: 2px 8px; border-radius: 4px; border: 1px solid ${latency === ms ? '#E57324' : '#475569'}; background: ${latency === ms ? '#E57324' : 'transparent'}; color: ${latency === ms ? '#fff' : '#94a3b8'}; cursor: pointer; font-size: 11px;">
                            ${ms === 0 ? 'Off' : ms + 'ms'}
                        </button>
                    `).join('')}
                    <input type="number" min="0" max="5000" step="10"
                        value="${presets.includes(latency) ? '' : latency}"
                        placeholder="Custom"
                        onchange="window.djustDebugPanel._setLatency(Number(this.value))"
                        style="width: 60px; padding: 2px 4px; background: #0f172a; border: 1px solid #475569; border-radius: 4px; color: #f1f5f9; font-size: 11px;" />
                    <span style="color: #64748b;">ms</span>
                    <span style="color: #475569; margin: 0 4px;">|</span>
                    <span style="color: #94a3b8;">Jitter:</span>
                    <input type="number" min="0" max="100" step="5"
                        value="${jitterPct}"
                        onchange="window.djustDebugPanel._setLatency(window.djust._simulatedLatency, Number(this.value) / 100)"
                        style="width: 45px; padding: 2px 4px; background: #0f172a; border: 1px solid #475569; border-radius: 4px; color: #f1f5f9; font-size: 11px;" />
                    <span style="color: #64748b;">%</span>
                </div>
            `;
        }
    });



    extendPanel(class extends DjustDebugPanel {
        // ---- Dockable panel: dock position + resize ----
        //
        // The panel used to be a hardcoded full-width bottom dock, which
        // covers bottom-anchored app UI (chat inputs, sticky footers).
        // It can now dock to the bottom, left, or right edge and be
        // resized by dragging its inner edge. Both preferences persist
        // per view via saveState()/loadState().

        _dockPositions() {
            return ['bottom', 'left', 'right'];
        }

        _clampDockSizes() {
            const vw = window.innerWidth || 1024;
            const vh = window.innerHeight || 768;
            const minHeight = 160;
            const minWidth = 320;
            const maxHeight = Math.max(minHeight, Math.round(vh * 0.9));
            const maxWidth = Math.max(minWidth, Math.round(vw * 0.9));
            this.state.panelHeight = Math.min(Math.max(this.state.panelHeight || 400, minHeight), maxHeight);
            this.state.panelWidth = Math.min(Math.max(this.state.panelWidth || 480, minWidth), maxWidth);
        }

        setDock(position) {
            if (!this._dockPositions().includes(position)) return;
            this.state.dock = position;
            if (this.state.isOpen) {
                this._applyDockStyles();
            } else {
                this._updateDockButtons();
                this._positionResizeHandle();
            }
            this.saveState();
        }

        _applyDockStyles() {
            this._clampDockSizes();
            const dock = this.state.dock;
            const base =
                'display: flex !important;' +
                'position: fixed !important;' +
                'background: #0f172a !important;' +
                'color: #f1f5f9 !important;' +
                'z-index: 999999 !important;';
            let style;
            if (dock === 'left') {
                style = base +
                    `top: 0 !important; bottom: 0 !important; left: 0 !important; right: auto !important;` +
                    `width: ${this.state.panelWidth}px !important; height: 100% !important;` +
                    'border-right: 2px solid #E57324 !important;' +
                    'box-shadow: 4px 0 12px rgba(0, 0, 0, 0.5) !important;';
            } else if (dock === 'right') {
                style = base +
                    `top: 0 !important; bottom: 0 !important; right: 0 !important; left: auto !important;` +
                    `width: ${this.state.panelWidth}px !important; height: 100% !important;` +
                    'border-left: 2px solid #E57324 !important;' +
                    'box-shadow: -4px 0 12px rgba(0, 0, 0, 0.5) !important;';
            } else {
                style = base +
                    `bottom: 0 !important; left: 0 !important; right: 0 !important; top: auto !important;` +
                    `width: 100% !important; height: ${this.state.panelHeight}px !important;` +
                    'border-top: 2px solid #E57324 !important;' +
                    'box-shadow: 0 -4px 12px rgba(0, 0, 0, 0.5) !important;';
            }
            this.panel.setAttribute('style', style);
            this._positionResizeHandle();
            this._updateDockButtons();
            this._updateButtonOffset();
        }

        _updateDockButtons() {
            if (!this.panel) return;
            this.panel.querySelectorAll('.djust-btn-dock').forEach((btn) => {
                btn.classList.toggle('active', btn.dataset.dock === this.state.dock);
            });
        }

        // Keep the floating toggle button visible next to the open panel
        // instead of underneath it.
        _updateButtonOffset() {
            if (!this.button) return;
            if (!this.state.isOpen) {
                this.button.style.bottom = '';
                this.button.style.right = '';
                return;
            }
            if (this.state.dock === 'bottom') {
                this.button.style.bottom = `${this.state.panelHeight + 16}px`;
                this.button.style.right = '';
            } else if (this.state.dock === 'right') {
                this.button.style.right = `${this.state.panelWidth + 16}px`;
                this.button.style.bottom = '';
            } else {
                this.button.style.bottom = '';
                this.button.style.right = '';
            }
        }

        _initDockUI() {
            this.panel.querySelectorAll('.djust-btn-dock').forEach((btn) => {
                btn.addEventListener('click', () => this.setDock(btn.dataset.dock));
            });
            this._createResizeHandle();
            this._updateDockButtons();
        }

        _createResizeHandle() {
            this.resizeHandle = document.createElement('div');
            this.resizeHandle.className = 'djust-resize-handle';
            this.resizeHandle.addEventListener('mousedown', (e) => this._startResize(e));
            this.panel.appendChild(this.resizeHandle);
            this._positionResizeHandle();
        }

        _positionResizeHandle() {
            if (!this.resizeHandle) return;
            const dock = this.state.dock;
            // The handle sits on the panel edge that faces the page:
            // top edge for a bottom dock, left edge for a right dock,
            // right edge for a left dock.
            this.resizeHandle.classList.toggle('djust-resize-ns', dock === 'bottom');
            this.resizeHandle.classList.toggle('djust-resize-ew-left', dock === 'right');
            this.resizeHandle.classList.toggle('djust-resize-ew-right', dock === 'left');
        }

        _startResize(e) {
            e.preventDefault();
            const dock = this.state.dock;
            const startX = e.clientX;
            const startY = e.clientY;
            const startHeight = this.state.panelHeight;
            const startWidth = this.state.panelWidth;
            this.resizeHandle.classList.add('dragging');

            const onMove = (ev) => {
                if (dock === 'bottom') {
                    this.state.panelHeight = startHeight + (startY - ev.clientY);
                } else if (dock === 'right') {
                    this.state.panelWidth = startWidth + (startX - ev.clientX);
                } else {
                    this.state.panelWidth = startWidth + (ev.clientX - startX);
                }
                // Re-applies styles with clamped sizes
                this._applyDockStyles();
            };
            const onUp = () => {
                document.removeEventListener('mousemove', onMove);
                document.removeEventListener('mouseup', onUp);
                this.resizeHandle.classList.remove('dragging');
                this.saveState();
            };
            document.addEventListener('mousemove', onMove);
            document.addEventListener('mouseup', onUp);
        }
    });


    extendPanel(class extends DjustDebugPanel {
        open() {
            this.state.isOpen = true;
            this._applyDockStyles();
            this.renderTabContent();
            this.saveState();
        }

        close() {
            this.state.isOpen = false;
            this.panel.setAttribute('style', 'display: none !important;');
            this._updateButtonOffset();
            this.saveState();
        }

        toggle() {
            if (this.state.isOpen) {
                this.close();
            } else {
                this.open();
            }
        }

        clear() {
            this.eventHistory = [];
            this.turnHistory = [];
            this._seenTurnIds = new Set();
            this.patchHistory = [];
            this.networkHistory = [];
            this.errorCount = 0;
            this.warningCount = 0;
            this.memoryHistory = [];
            this.totalContextSize = 0;
            this.contextSizeCount = 0;
            this.updateErrorBadge();
            this.updateCounter('event-count', 0);
            this.updateCounter('patch-count', 0);
            this.updateCounter('error-count', 0);
            this.updateCounter('warning-count', 0);
            this.renderTabContent();
        }

        // State persistence — scoped per view
        _stateKey() {
            const viewName = (window.DJUST_DEBUG_INFO && window.DJUST_DEBUG_INFO.view_class) || 'global';
            return `djust-debug-state:${viewName}`;
        }

        saveState() {
            // Only persist UI preferences, not data or filters
            const uiState = {
                isOpen: this.state.isOpen,
                activeTab: this.state.activeTab,
                dock: this.state.dock,
                panelHeight: this.state.panelHeight,
                panelWidth: this.state.panelWidth,
            };
            localStorage.setItem(this._stateKey(), JSON.stringify(uiState));
        }

        loadState() {
            const saved = localStorage.getItem(this._stateKey());
            if (saved) {
                try {
                    const parsedState = JSON.parse(saved);
                    // Merge only UI preferences into state
                    this.state.isOpen = parsedState.isOpen || false;
                    this.state.activeTab = parsedState.activeTab || 'events';
                    if (this._dockPositions().includes(parsedState.dock)) {
                        this.state.dock = parsedState.dock;
                    }
                    if (Number.isFinite(parsedState.panelHeight)) {
                        this.state.panelHeight = parsedState.panelHeight;
                    }
                    if (Number.isFinite(parsedState.panelWidth)) {
                        this.state.panelWidth = parsedState.panelWidth;
                    }
                    this._updateDockButtons();
                    this._positionResizeHandle();

                    // Restore panel visibility and active tab if saved
                    if (parsedState.isOpen || parsedState.activeTab) {
                        setTimeout(() => {
                            if (parsedState.isOpen) this.open();
                            if (parsedState.activeTab) this.switchTab(parsedState.activeTab);
                        }, 0);
                    }
                } catch (e) {
                    console.warn('[djust] Failed to load debug panel state:', e);
                }
            }
        }

        // Event listeners
        attachEventListeners() {
            // Keyboard shortcuts
            this.keydownHandler = (e) => {
                const isMac = navigator.platform.match(/Mac/);
                const ctrlKey = isMac ? e.metaKey : e.ctrlKey;

                if (ctrlKey && e.shiftKey) {
                    switch (e.key.toUpperCase()) {
                        case 'D':
                            e.preventDefault();
                            this.toggle();
                            break;
                        case 'F':
                            e.preventDefault();
                            if (this.state.isOpen) {
                                this.panel.querySelector('.djust-search').focus();
                            }
                            break;
                        case 'C':
                            e.preventDefault();
                            if (this.state.isOpen) {
                                this.clear();
                            }
                            break;
                    }
                }
            };
            document.addEventListener('keydown', this.keydownHandler);

            // Panel controls
            this.panel.querySelector('.djust-btn-close').addEventListener('click', () => this.close());
            this.panel.querySelector('.djust-btn-clear').addEventListener('click', () => this.clear());
            this.panel.querySelector('.djust-btn-export').addEventListener('click', () => this.export());
            this.panel.querySelector('.djust-btn-import').addEventListener('click', () => this.import());

            // Search
            const searchInput = this.panel.querySelector('.djust-search');
            searchInput.addEventListener('input', (e) => {
                this.state.searchQuery = e.target.value;
                this.performSearch();
            });
        }

        performSearch() {
            this.renderTabContent();
        }

        export() {
            const data = {
                version: '1.0.0',
                timestamp: Date.now(),
                events: this.eventHistory,
                timings: this.turnHistory || [],
                network: this.networkHistory,
                patches: this.patchHistory,
                state: this.state
            };

            const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `djust-debug-${Date.now()}.json`;
            a.click();
            URL.revokeObjectURL(url);
        }

        import() {
            const input = document.createElement('input');
            input.type = 'file';
            input.accept = 'application/json';
            input.onchange = (e) => {
                const file = e.target.files[0];
                if (file) {
                    const reader = new FileReader();
                    reader.onload = (e) => {
                        try {
                            const data = JSON.parse(e.target.result);
                            this.eventHistory = data.events || [];
                            this.turnHistory = [];
                            this._seenTurnIds = new Set();
                            if (Array.isArray(data.timings)) {
                                for (const item of [...data.timings].reverse()) {
                                    this.captureTurnTiming(item);
                                }
                            }
                            this.networkHistory = data.network || [];
                            this.patchHistory = data.patches || [];
                            this.renderTabContent();
                            if (globalThis.djustDebug) console.log('[djust] Debug session imported successfully');
                        } catch (err) {
                            console.error('[djust] Failed to import debug session:', err);
                        }
                    };
                    reader.readAsText(file);
                }
            };
            input.click();
        }

        destroy() {
            // Remove event listeners
            if (this.keydownHandler) {
                document.removeEventListener('keydown', this.keydownHandler);
            }

            // Remove DOM elements
            if (this.button && this.button.parentNode) {
                this.button.remove();
            }
            if (this.panel && this.panel.parentNode) {
                this.panel.remove();
            }

            // Clear data
            this.eventHistory = [];
            this.turnHistory = [];
            this._seenTurnIds = new Set();
            this.networkHistory = [];
            this.patchHistory = [];
            this.stateHistory = [];
            this.components = null;
            this.variables = {};

            if (globalThis.djustDebug) console.log('[djust] Debug panel destroyed');
        }
    });

    // Export DjustDebugPanel to window for manual initialization
    window.DjustDebugPanel = DjustDebugPanel;

})();
