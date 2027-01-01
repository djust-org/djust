import { DjustDebugPanel, extendPanel } from './00-panel-core.ts';


    extendPanel(class extends DjustDebugPanel {
        // ====================================================================
        // Turn-Timing Flamebar Tab (#4521)
        // ====================================================================

        _toNonNegNumber(val: any) {
            const n = Number(val);
            return Number.isFinite(n) && n > 0 ? n : 0;
        }

        _fallbackHint(reason: string) {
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

        _highlightAdvice(kind: any, fallbackReason: any) {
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

        analyzeTurnHighlights(t: any) {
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
                const phases: [string, number][] = [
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

        captureTurnTiming(rawTiming: any) {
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

            const entry: Params = {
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
                    .filter((h: any) => h && typeof h === 'object')
                    .map((h: any) => ({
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

        _percentileMs(values: number[], pct: number) {
            if (!values || values.length === 0) return 0;
            const sorted = [...values].sort((a, b) => a - b);
            if (sorted.length === 1) return sorted[0];
            const k = (sorted.length - 1) * (pct / 100);
            const lo = Math.floor(k);
            const hi = Math.min(lo + 1, sorted.length - 1);
            const loVal = sorted.at(lo);
            const hiVal = sorted.at(hi);
            return loVal! + (hiVal! - loVal!) * (k - lo);
        }

        renderFlamebarTrack(t: any, maxTotalMs: number, compact = false) {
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

        renderTurnHighlightBadges(highlights: any) {
            if (!Array.isArray(highlights) || highlights.length === 0) return '';
            return highlights.map(h => {
                const sev = h.severity === 'error' ? 'error' : 'warning';
                const kind = this.escapeHtml(h.kind || 'warning');
                return `<span class="turn-highlight-badge severity-${sev}" data-highlight-kind="${kind}" title="${this.escapeHtml(h.detail || h.label)}">⚠ ${this.escapeHtml(h.label)}</span>`;
            }).join('');
        }

        renderTurnBreakdownTable(t: any) {
            const total = Math.max(t.total || 0, 0.001);
            const pct = (ms: number) => `${Math.min(100, (ms / total) * 100).toFixed(1)}%`;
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

            const filtered = history.filter((t: any) => {
                if (transportFilter !== 'all' && t.transport !== transportFilter) return false;
                if (flaggedOnly && (!t.highlights || t.highlights.length === 0)) return false;
                if (searchQuery) {
                    const haystack = [
                        t.event,
                        t.transport,
                        t.fallback_reason || '',
                        ...(t.highlights || []).map((h: any) => `${h.kind} ${h.label} ${h.detail}`),
                    ].join(' ').toLowerCase();
                    if (!haystack.includes(searchQuery)) return false;
                }
                return true;
            });

            const totals = filtered.map((t: any) => t.total);
            const maxTotalMs = totals.length > 0 ? Math.max(...totals, 1) : 1;
            const p50 = this._percentileMs(totals, 50);
            const p95 = this._percentileMs(totals, 95);
            const flaggedCount = history.filter((t: any) => t.highlights && t.highlights.length > 0).length;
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
                    filtered.map((t: any, idx: number) => {
                        const hasHighlights = t.highlights && t.highlights.length > 0;
                        const hasErrorHighlight = hasHighlights && t.highlights.some((h: any) => h.severity === 'error');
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
                                            ${t.highlights.map((h: any) => {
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

        toggleTurnRow(btnElement: HTMLElement) {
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

        onTimingTransportFilter(value: any) {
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
