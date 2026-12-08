import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { openPage, waitFor } from './browser.mjs';
import { exportedFull } from './estates.mjs';

const ROOT = fileURLToPath(new URL('../..', import.meta.url));
const DECISION = 'decision-release';

const html = exportedFull((root) => {
  execFileSync(
    'uv',
    ['run', 'tm', 'decision', 'add', 'Ship the release?', '--slug', 'release', '--blocks-landing', 'S1-P1-ready', '--blocks', 'S1-P1-blocked', '-C', root],
    { cwd: ROOT, stdio: 'pipe' },
  );
});

const outlined = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#map .bk')].map((e) => [e.dataset.id, e.className.match(/bk-\\w+/)[0], getComputedStyle(e).outlineStyle]))`).then(JSON.parse);
const held = (page, id) => page.eval(`JSON.stringify(openDecsFor(${JSON.stringify(id)}).map((d) => d.id))`).then(JSON.parse);

test('selecting a decision outlines the landing it holds apart from the steps it holds', async () => {
  const page = await openPage({ html, path: '/#/map' });
  try {
    assert.deepEqual(await page.eval(`JSON.stringify(store.estate.decisions.find((d) => d.id === '${DECISION}').landing)`).then(JSON.parse), ['S1-P1-ready']);
    await page.eval(`go({ item: '${DECISION}' })`);
    await waitFor(() => page.eval(`document.querySelectorAll('#map .bk').length === 2`), 'held nodes outlined');
    assert.deepEqual((await outlined(page)).sort(), [['S1-P1-blocked', 'bk-edge', 'solid'], ['S1-P1-ready', 'bk-landing', 'double']]);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a decision on the landing holds the task only once merging is its next step', async () => {
  const page = await openPage({ html, path: '/#/map' });
  try {
    assert.deepEqual(await held(page, 'S1-P1-blocked'), [DECISION]);
    assert.deepEqual(await held(page, 'S1-P1-ready'), []);
    assert.equal(await page.eval(`taskState(store.estate.nodes['S1-P1-ready'], store.estate)`), 'ready');
    await page.eval(`Object.assign(store.estate.nodes['S1-P1-ready'], { status: 'MERGING', state: 'AWAITING_DECISION' })`);
    assert.deepEqual(await held(page, 'S1-P1-ready'), [DECISION]);
    await page.eval(`Object.assign(store.estate.nodes['S1-P1-ready'], { status: 'MERGING', state: 'MERGING' })`);
    assert.deepEqual(await held(page, 'S1-P1-ready'), []);
    await page.eval(`Object.assign(store.estate.nodes['S1-P1-ready'], { status: 'READY', state: 'READY', sched: [[0, 'merge', 'planned']] })`);
    assert.deepEqual(await held(page, 'S1-P1-ready'), [DECISION]);
  } finally {
    await page.close();
  }
});

test("the task's relations tag the decision that holds only its landing", async () => {
  const page = await openPage({ html, path: '/#/now?item=S1-P1-ready&tab=relations' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#pbody .rrow[data-id="${DECISION}"]')`), 'decision row drawn');
    assert.equal(await page.eval(`document.querySelector('#pbody .rrow[data-id="${DECISION}"] .tag')?.textContent`), 'landing');
    await page.eval(`go({ item: 'S1-P1-blocked', tab: 'relations' })`);
    await waitFor(() => page.eval(`!!document.querySelector('#pbody .rrow[data-id="${DECISION}"]')`), 'blocked row drawn');
    assert.equal(await page.eval(`document.querySelector('#pbody .rrow[data-id="${DECISION}"] .tag')`), null);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});
