/** Debug panel bugs from the full review, on the built panel. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPanel } from './helpers/debug-panel-harness.js';

describe('debug panel', () => {
    let panel;
    const content = () => panel.panel.querySelector('.djust-tab-content');
    beforeEach(() => { panel = createPanel(); document.body.append(panel.panel); });
    afterEach(() => { panel.destroy(); });

    it('opens a row of the Variables tab', () => {
        const item = document.createElement('div');
        item.innerHTML = '<div class="variable-header"><span class="expand-icon"></span></div>'
            + '<div class="variable-details" style="display: none;"></div>';
        panel.toggleExpand(item.firstChild);
        expect(item.lastChild.style.display).toBe('block');
    });

    it('copies and opens the row that is shown while a search is active', () => {
        const messages = ['ping', 'save'].map(type => ({type, direction: 'sent', size: 1, timestamp: 1, payload: {type}}));
        panel.networkHistory = messages;
        panel.stateHistory = ['alpha', 'beta'].map(eventName => ({eventName, trigger: 'event', timestamp: 1, state: {}}));
        panel.state.searchQuery = 'save';
        expect(panel.renderNetworkTab()).toContain('copyNetworkPayload(this, 1)');
        panel.state.searchQuery = 'beta';
        expect(panel.renderStateTab()).toContain('toggleStateEntry(1)');
    });

    it('keeps the event filter focused while typing', () => {
        panel.eventHistory = [{handler: 'save', timestamp: 1}];
        panel.state.activeTab = 'events';
        panel.renderTabContent();
        const input = content().querySelector('.events-filter-input');
        input.focus();
        input.value = 'sa';
        input.setSelectionRange(1, 1);
        panel.onEventNameFilter('sa');
        expect(document.activeElement.className).toBe('events-filter-input');
        expect(document.activeElement).not.toBe(input);
        expect(document.activeElement.selectionStart).toBe(1);
    });

    it('counts patches and lists high priority first', () => {
        panel.processDebugInfo({patches: [{}, {}]});
        expect(panel.patchHistory[0].count).toBe(2);
        const html = panel.renderRecommendationsList(['low', 'high', 'medium'].map(priority => ({priority, title: priority})));
        expect(html.match(/\d\. \w+/g)).toEqual(['1. high', '2. medium', '3. low']);
        vi.restoreAllMocks();
    });
});
