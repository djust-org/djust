// A layout switch (40-dj-layout.ts) and Turbo both replace <body>. Observers
// that a module installs once must keep working on the new one.
import { describe, it, expect } from 'vitest';
import { JSDOM } from 'jsdom';
import fs from 'fs';

const client = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));

async function pageWithNewBody() {
    const { window } = new JSDOM('<!DOCTYPE html><html><head></head><body></body></html>', {
        runScripts: 'dangerously', url: 'http://localhost/',
    });
    window.console.log = () => {};
    window.eval(client);
    await tick();
    const body = window.document.createElement('body');
    body.innerHTML = '<div id="a" data-djust-activity="panel" hidden></div><p id="sound"></p>';
    window.document.body.replaceWith(body);
    await tick();
    return window;
}

describe('observers after <body> was replaced', () => {
    it('an activity that is shown still says so', async () => {
        const window = await pageWithNewBody();
        const shown = [];
        window.document.addEventListener('djust:activity-shown', (e) => shown.push(e.detail.name));
        window.document.getElementById('a').removeAttribute('hidden');
        await tick();
        expect(shown).toEqual(['panel']);
        window.close();
    });

    it('a new dj-audio element still syncs the player', async () => {
        const window = await pageWithNewBody();
        let synced = 0;
        window.djustAudio = { sync: () => { synced += 1; } };
        window.document.getElementById('sound').setAttribute('dj-audio', 'x');
        await tick();
        expect(synced).toBeGreaterThan(0);
        window.close();
    });
});
