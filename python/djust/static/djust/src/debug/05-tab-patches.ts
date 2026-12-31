import { DjustDebugPanel, extendPanel } from './00-panel-core.ts';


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
                        return this.patchHistory.filter((entry: any) => {
                            if (!searchQuery) return true;
                            const types = entry.patches ? entry.patches.map((p: any) => p.type || p.op || 'update').join(' ').toLowerCase() : '';
                            const paths = entry.patches ? entry.patches.map((p: any) => p.path || '').join(' ').toLowerCase() : '';
                            const values = entry.patches ? entry.patches.map((p: any) => p.value != null ? JSON.stringify(p.value) : '').join(' ').toLowerCase() : '';
                            return types.includes(searchQuery) || paths.includes(searchQuery) || values.includes(searchQuery);
                        });
                    })().map((entry: any, index: number) => {
                        const hasDetails = entry.patches && entry.patches.length > 0;
                        const patchTypes = [...new Set(entry.patches.map((p: any) => p.type || p.op || 'update'))];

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
                                        ${entry.patches.map((patch: any, pIdx: number) => `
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
