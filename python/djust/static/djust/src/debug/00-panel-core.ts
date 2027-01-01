    // The panel's class. This file holds its state and start-up; each module
    // after it adds the methods of one part with extendPanel().
    /** Each module adds methods to the panel, so its members are open-ended. */
    export interface DjustDebugPanel {
        [member: string]: any;
    }
    export class DjustDebugPanel {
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
    export function extendPanel(part: typeof DjustDebugPanel) {
        for (const name of Object.getOwnPropertyNames(part.prototype)) {
            if (name === 'constructor') continue;
            Object.defineProperty(DjustDebugPanel.prototype, name,
                Object.getOwnPropertyDescriptor(part.prototype, name)!);
        }
    }
