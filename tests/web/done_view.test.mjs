import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

async function page(hash, mutate) {
  const data = structuredClone(seeded('full'));
  mutate(data.estate);
  const p = loadPage({ url: `/export.html#/${hash}`, beforeScripts: (w) => { w.STATIC_DATA = data; } });
  p.document.measure = (el) => (el.className === 'spchips' ? { width: 1000 } : null);
  await p.settle();
  return p;
}

const doneSpec = (e) => {
  e.nodes.S2.status = 'DONE';
  e.nodes.S2.sched = structuredClone(e.nodes['S2-P'].sched);
  e.runs = e.runs.filter((r) => r.node !== 'S2').concat(e.runs.filter((r) => r.node === 'S2-P').map((r) => ({ ...r, node: 'S2' })));
};
const doneCards = (p) => JSON.parse(p.run('JSON.stringify(nwBoard(store.estate).done.map((x) => x.t.id))'));

test('a Done node reads done, and Now keeps a Done task whose plan is still open', async () => {
  const p = await page('now', () => {});
  assert.equal(p.run('nodeState(store.estate.nodes["S1-P3-t"], store.estate)'), 'done');
  assert.ok(doneCards(p).includes('S1-P3-t'));
  assert.ok(doneCards(p).includes('S1-P1-landed'));
});

test('Now leaves out a Done task under a Done plan and keeps the Done plan under an open spec', async () => {
  const p = await page('now', () => {});
  const cards = doneCards(p);
  assert.ok(cards.includes('S2-P'));
  assert.ok(!cards.includes('S2-P-t'));
});

test('Now leaves out a Done plan under a Done spec with its tasks', async () => {
  const p = await page('now', doneSpec);
  const cards = doneCards(p);
  assert.ok(cards.includes('S2'));
  assert.ok(!cards.includes('S2-P'));
  assert.ok(!cards.includes('S2-P-t'));
});

test('Specs keeps every row under a Done spec once it is expanded', async () => {
  const p = await page('specs', doneSpec);
  const ids = () => p.$$('.trow').map((r) => r.getAttribute('data-id'));
  assert.ok(ids().includes('S2'));
  p.$('.trow[data-id="S2"] [data-act="tog"]').click();
  assert.ok(ids().includes('S2-P'));
  p.$('.trow[data-id="S2-P"] [data-act="tog"]').click();
  assert.ok(ids().includes('S2-P-t'));
  assert.equal(p.$('.trow[data-id="S2"] .ic').getAttribute('aria-label'), 'Done');
});
