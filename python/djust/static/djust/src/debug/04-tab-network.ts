import { DjustDebugPanel, extendPanel } from './00-panel-core.ts';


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
            const filtered = searchQuery ? messages.filter((msg: any) => {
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
                    ${filtered.map((msg: any, index: number) => {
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

        copyNetworkPayload(btnElement: HTMLElement, index: number) {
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
