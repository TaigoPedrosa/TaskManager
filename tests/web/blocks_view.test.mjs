import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openShim, waitFor } from './browser.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;

async function withPage(opts, fn) {
  const page = await openShim(opts);
  try {
    const out = await fn(page);
    assert.deepEqual(page.errors, []);
    return out;
  } finally {
    await page.close();
  }
}

test('a node blocked by another reads blocked in the page, and every other seeded task keeps its state', async () => {
  const { estate } = seeded('full');
  await withPage({ variant: 'full' }, async (page) => {
    const states = await page.eval(`JSON.stringify(Object.fromEntries(Object.values(store.estate.nodes).filter((n) => n.kind === 'task').map((n) => [n.id, taskState(n)])))`).then(JSON.parse);
    const blocked = Object.values(estate.nodes).filter((n) => n.state.startsWith('BLOCKED_BY_') && n.kind === 'task').map((n) => n.id).sort();
    assert.deepEqual(blocked, ['S1-P1-blocked', 'S1-P1-overlap', 'S1-P2-inherited']);
    for (const id of blocked) assert.equal(states[id], 'blocked', id);
    const rest = Object.fromEntries(Object.entries(states).filter(([id]) => !blocked.includes(id)));
    assert.deepEqual(rest, {
      'FIN-P-d': 'deferred',
      'FIN-P-s': 'superseded',
      'FIN-P-t': 'done',
      'OLD-P-t': 'abandoned',
      'S1-P1-failing': 'failed',
      'S1-P1-fixing': 'fix',
      'S1-P1-held': 'held',
      'S1-P1-implementing': 'implement',
      'S1-P1-investigating': 'investigate',
      'S1-P1-landed': 'done',
      'S1-P1-merging': 'merge',
      'S1-P1-owed': 'queued-investigate',
      'S1-P1-queued': 'wait-merge',
      'S1-P1-ready': 'ready',
      'S1-P1-reviewing': 'review',
      'S1-P1-waiting': 'waiting',
      'S1-P3-t': 'done',
      'S2-P-t': 'done',
      'S2-Q-t': 'done',
    });
    assert.equal(await page.eval(`nodeState(store.estate.nodes['S1-P2'])`), 'blocked');
  });
});

test('the Now board lists the blocked tasks with the blocked ones, not the ready ones', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    const chip = (id) => page.eval(`!!${q(`#ahead .chip[data-id="${id}"]`)} && ${q(`#ahead .chip[data-id="${id}"]`)}.classList.contains('rdy')`);
    for (const id of ['S1-P2-inherited', 'S1-P1-overlap']) assert.equal(await chip(id), false, id);
    assert.equal(await chip('S1-P1-ready'), true);
  });
});

test('the panel of a blocked node links each blocker with its kind, and a node with none shows no list', async () => {
  const { estate } = seeded('full');
  for (const [id, kind] of [['S1-P2', 'edge'], ['S1-P1-blocked', 'edge'], ['S1-P2-inherited', 'inherited'], ['S1-P1-overlap', 'overlap']]) {
    await withPage({ variant: 'full', path: `/#/now?item=${id}` }, async (page) => {
      await waitFor(() => page.eval(`!!${q('#pbody .facts')}`), 'the panel');
      const want = estate.nodes[id].blocked_by;
      assert.equal(want[0][1], kind);
      const got = await page.eval(`${qa('#pbody [data-blocker]')}.map((c) => [c.dataset.id, c.dataset.blocker, c.querySelector('.tag').textContent])`);
      assert.deepEqual(got, want.map(([b, k]) => [b, k, k]));
      await page.click(`#pbody [data-blocker="${kind}"]`);
      await waitFor(() => page.eval(`route.item === ${JSON.stringify(want[0][0])}`), 'the blocker opens');
    });
  }
  await withPage({ variant: 'full', path: '/#/now?item=S1-P1-ready' }, async (page) => {
    await waitFor(() => page.eval(`!!${q('#pbody .facts, #pbody .strip')}`), 'the panel');
    assert.equal(await page.eval(`${qa('#pbody .facts .k')}.filter((k) => k.textContent === 'Blocked by').length`), 0);
  });
});
