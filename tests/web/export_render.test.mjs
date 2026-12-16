import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { openPage, waitFor } from './browser.mjs';
import { FakeSocket, loadPage } from './dom.mjs';
import { exportedFull } from './estates.mjs';

const ROOT = fileURLToPath(new URL('../..', import.meta.url));
const HOSTILE = '<!--<script>window.x=1</script>';
const DECISION = 'decision-release';

const html = exportedFull((root) => {
  const file = path.join(root, 'context.md');
  // A code span, because the panel sanitises raw markup away and this must read back as text.
  writeFileSync(file, `\`${HOSTILE}\``);
  execFileSync('uv', ['run', 'tm', 'section', 'set', 'S1:context', '--file', file, '-C', root], { cwd: ROOT, stdio: 'ignore' });
  execFileSync(
    'uv',
    ['run', 'tm', 'decision', 'add', 'Ship the release?', '--slug', 'release', '--blocks-merge', 'S1-P1-ready', '--blocks', 'S1-P1-blocked', '-C', root],
    { cwd: ROOT, stdio: 'pipe' },
  );
});
const data = JSON.parse(/<script>window\.STATIC_DATA = (.*?);<\/script>/s.exec(html)[1]);

function open(url) {
  FakeSocket.last = null;
  return loadPage({ html, url });
}

const outlined = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#map .bk')].map((e) => [e.dataset.id, e.className.match(/bk-\\w+/)[0], getComputedStyle(e).outlineStyle]))`).then(JSON.parse);
const held = (page, id) => page.eval(`JSON.stringify(openDecsFor(${JSON.stringify(id)}).map((d) => d.id))`).then(JSON.parse);

test('an export whose spec context holds script markup runs, lists the seeded tasks and shows the markup as text', async () => {
  const page = await openPage({ html, path: '/#/now?item=S1&tab=overview' });
  try {
    await waitFor(() => page.eval(`document.querySelector("#pbody .mdx") !== null`), "the panel sections");
    assert.deepEqual(page.errors, []);
    assert.equal(await page.eval('typeof window.x'), 'undefined');
    assert.ok((await page.eval(`document.querySelectorAll('.card').length`)) > 0, 'the Now view lists tasks');
    assert.ok(await page.eval(`document.getElementById('pbody').textContent.includes(${JSON.stringify(HOSTILE)})`), 'the section reads literally');
  } finally {
    await page.close();
  }
});

test('store.js reads the export: its estate, its events in the windows, no socket', async () => {
  assert.ok(data.events.events.length > 0);
  const page = open('/export.html#/now');
  assert.equal(FakeSocket.last, null);
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(store.estate)')), data.estate);
  page.run("store.setWindow('timeline', {})");
  await page.settle();
  const win = JSON.parse(page.run('JSON.stringify(store.windows.timeline)'));
  assert.equal(win.total, data.events.events.length);
  assert.deepEqual(win.events.map((e) => e.id), data.events.events.map((e) => e.id).slice(0, win.events.length));
});

test('/now renders the seeded tasks and opening an item sets the hash route', async () => {
  const page = open('/export.html#/now');
  await page.settle();
  const tasks = Object.values(data.estate.nodes).filter((n) => n.kind === 'task');
  assert.ok(tasks.length > 0);
  const cards = page.$$('.card');
  assert.ok(cards.length > 0);
  const ids = new Set(cards.map((c) => c.getAttribute('data-id')));
  assert.ok(tasks.some((t) => ids.has(t.id)), 'a seeded task is drawn');
  const id = cards[0].getAttribute('data-id');
  cards[0].dispatchEvent(new page.window.Event('click'));
  await page.settle();
  assert.equal(page.window.location.pathname, '/export.html');
  assert.equal(page.window.location.hash, `#/now?item=${id}`);
});

test('selecting a decision outlines the landing it holds apart from the steps it holds', async () => {
  const page = await openPage({ html, path: '/#/map' });
  try {
    assert.deepEqual(await page.eval(`JSON.stringify(store.estate.decisions.find((d) => d.id === '${DECISION}').merge)`).then(JSON.parse), ['S1-P1-ready']);
    await page.eval(`go({ item: '${DECISION}' })`);
    await waitFor(() => page.eval(`document.querySelectorAll('#map .bk').length === 2`), 'held nodes outlined');
    assert.deepEqual((await outlined(page)).sort(), [['S1-P1-blocked', 'bk-edge', 'solid'], ['S1-P1-ready', 'bk-merge', 'double']]);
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

test("the task's relations tag the decision that holds only its merge", async () => {
  const page = await openPage({ html, path: '/#/now?item=S1-P1-ready&tab=relations' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#pbody .rrow[data-id="${DECISION}"]')`), 'decision row drawn');
    assert.equal(await page.eval(`document.querySelector('#pbody .rrow[data-id="${DECISION}"] .tag')?.textContent`), 'merge');
    await page.eval(`go({ item: 'S1-P1-blocked', tab: 'relations' })`);
    await waitFor(() => page.eval(`!!document.querySelector('#pbody .rrow[data-id="${DECISION}"]')`), 'blocked row drawn');
    assert.equal(await page.eval(`document.querySelector('#pbody .rrow[data-id="${DECISION}"] .tag')`), null);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('the export labels an abandoned spec Abandoned and a merged one Done in Specs', async () => {
  const page = await openPage({ html, path: '/#/specs' });
  try {
    await waitFor(() => page.eval(`document.querySelector('.trow[data-id="OLD"]') !== null`), 'the specs rows');
    const label = (id) => page.eval(`document.querySelector('.trow[data-id="${id}"] .ic').getAttribute('aria-label')`);
    assert.equal(await label('OLD'), 'Abandoned');
    assert.equal(await label('FIN'), 'Done');
  } finally {
    await page.close();
  }
});
