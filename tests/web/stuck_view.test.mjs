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
