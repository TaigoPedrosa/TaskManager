import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';

test('the map draws a node in a wait cycle in the no-wave row and every other node on its wave', async () => {
  const page = await openPage({ variant: 'waitcycle', path: '/#/map' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#map .blk[data-id="C-P-2"]')`), 'the stuck block');
    const drawn = JSON.parse(await page.eval(`(() => {
      const top = (id) => parseFloat(document.querySelector('#map .blk[data-id="' + id + '"]').style.top);
      return JSON.stringify({
        stuck: top('C-P-2'),
        waved: top('A-P-1'),
        total: store.estate.meta.total,
        cells: document.querySelectorAll('#map .blk[data-id="C-P-2"] .st-stuck').length,
        gutter: !!document.querySelector('#mgut [data-tip="no wave"]'),
        tint: document.querySelector('#map .blk[data-id="C-P-2"]').className.includes('tint-stuck'),
      });
    })()`));
    assert.ok(drawn.stuck > drawn.waved, 'the stuck block sits below every waved block');
    assert.equal(drawn.cells, 1);
    assert.ok(drawn.gutter, 'the gutter names the no-wave row');
    assert.ok(drawn.tint);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('the panel strip draws a stuck node as stuck with no wave and the pending list keeps it', async () => {
  const page = await openPage({ variant: 'waitcycle', path: '/#/now?item=C-P-2' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('.strip .cell')`), 'the strip');
    const cells = JSON.parse(await page.eval(`JSON.stringify([...document.querySelectorAll('.strip .cell')].filter((c) => c.querySelector('.nm').textContent !== 'Land').map((c) => [!!c.querySelector('.st-stuck'), !!c.querySelector('.wv')]))`));
    assert.ok(cells.length > 0);
    assert.ok(cells.every(([stuck, wave]) => stuck && !wave));
    const ahead = await page.eval(`[...document.querySelectorAll('#ahead .chip')].some((c) => c.dataset.id === 'C-P-2')`);
    assert.ok(ahead, 'the pending list holds the stuck node');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('no wave is printed for a node in a wait cycle in the panel or the stats table', async () => {
  const page = await openPage({ variant: 'waitcycle', path: '/#/now?item=C-P-2' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('[data-part="wait_cycle"] .rrow')`), 'the wait cycle section');
    const rows = await page.eval(`[...document.querySelectorAll('[data-part="wait_cycle"] .rrow')].filter((r) => r.querySelector('.wv') && !store.estate.nodes[r.dataset.id].kind === 'task').length`);
    assert.equal(rows, 0, 'a knot task row carries no wave chip');
    await page.eval(`go({ item: 'C-P' })`);
    await waitFor(() => page.eval(`document.querySelector('.facts .k')?.textContent === 'Progress'`), 'the plan panel');
    const fact = await page.eval(`(() => { const ks = [...document.querySelectorAll('.facts .k')]; return ks.find((k) => k.textContent === 'Waves').nextElementSibling.textContent.trim(); })()`);
    assert.equal(fact, '1–2', 'the plan reads the waves of its tasks that have one');
    const waves = JSON.parse(await page.eval(`(() => { const d = document.createElement('div'); d.innerHTML = stSpecTable(store.estate, { rs: [], lead: [] }); return JSON.stringify([...d.querySelectorAll('tr.click')].map((r) => r.lastElementChild.textContent)); })()`));
    const total = await page.eval(`store.estate.meta.total`);
    assert.ok(waves.length > 0 && waves.every((w) => !w.split('–').includes(String(total + 1))));
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a stuck node with an open decision still lands in the no-wave row of the pending list', async () => {
  const page = await openPage({ variant: 'waitcycle', path: '/#/now' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#ahead .chip')`), 'the pending list');
    const rows = JSON.parse(await page.eval(`(() => {
      const E = store.estate;
      E.decisions.push({ id: 'd-knot', state: 'open', holds: ['C-P-2'], raised: E.meta.now, at: null, spec: 'C' });
      return JSON.stringify(nwAhead(E).rows.map((r) => [r.key, r.items.map((x) => (x.t || x.c).id)]));
    })()`));
    const stuck = rows.find(([key]) => key === 'stuck');
    assert.ok(stuck && stuck[1].includes('C-P-2'), 'the waiting knot node is in the no-wave row');
    assert.ok(!rows.filter(([key]) => key !== 'stuck').some(([, ids]) => ids.includes('C-P-2')));
  } finally {
    await page.close();
  }
});

test('the map state filter offers No wave and keeps a stuck task', async () => {
  const page = await openPage({ variant: 'waitcycle', path: '/#/map' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#map .blk[data-id="C-P-2"]')`), 'the stuck block');
    assert.ok(await page.eval(`mapGroups(store.estate).some(([g, o]) => g === 'State' && o.some(([k, l]) => k === 'st:stuck' && l === 'No wave'))`));
    await page.eval(`MAP.f['st:stuck'] = true; draw()`);
    assert.ok(await page.eval(`!!document.querySelector('#map .blk[data-id="C-P-2"]')`));
    assert.equal(await page.eval(`!!document.querySelector('#map .blk[data-id="A-P-1"]')`), false);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a stuck task with finished steps keeps their cells on their waves above its no-wave cell', async () => {
  const page = await openPage({ variant: 'waitcycle', path: '/#/map' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#map .blk[data-id="C-P-2"]')`), 'the stuck block');
    const cells = JSON.parse(await page.eval(`(() => {
      const t = store.estate.nodes['C-P-2'];
      t.sched = [[1, 'implement', 'done'], ...t.sched];
      draw();
      return JSON.stringify([...document.querySelectorAll('#map .blk[data-id="C-P-2"] .mapcell')].map((c) => [parseFloat(c.style.top), !!c.querySelector('.st-stuck')]));
    })()`));
    assert.equal(cells.length, 2);
    assert.equal(cells[0][1], false);
    assert.equal(cells[1][1], true);
    assert.ok(cells[1][0] > cells[0][0]);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});
