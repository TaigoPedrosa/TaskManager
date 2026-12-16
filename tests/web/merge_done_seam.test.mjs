import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { loadPage } from './dom.mjs';

const data = JSON.parse(fs.readFileSync(new URL('../../.pytest_cache/merge_done_body.json', import.meta.url), 'utf8'));

async function page(hash) {
  const p = loadPage({ url: `/export.html#/${hash}`, beforeScripts: (w) => { w.STATIC_DATA = structuredClone(data); } });
  p.document.measure = (el) => (el.className === 'spchips' ? { width: 1000 } : null);
  await p.settle();
  return p;
}

test('Now keeps the Done spec in its Done column and none of its plan or tasks', async () => {
  const p = await page('now');
  const cards = JSON.parse(p.run('JSON.stringify(nwBoard(store.estate).done.map((x) => x.t.id))'));
  assert.deepEqual(cards, ['W1']);
});

test('Specs lists the Done spec, its plan and both tasks once each is expanded', async () => {
  const p = await page('specs');
  const ids = () => p.$$('.trow').map((r) => r.getAttribute('data-id'));
  assert.deepEqual(ids(), ['W1']);
  p.$('.trow[data-id="W1"] [data-act="tog"]').click();
  assert.deepEqual(ids(), ['W1', 'W1-P']);
  p.$('.trow[data-id="W1-P"] [data-act="tog"]').click();
  assert.deepEqual(ids(), ['W1', 'W1-P', 'W1-P-a', 'W1-P-b']);
  assert.equal(p.$('.trow[data-id="W1"] .ic').getAttribute('aria-label'), 'Done');
});
