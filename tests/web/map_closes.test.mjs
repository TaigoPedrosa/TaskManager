import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';

test('selecting a task whose row names a closes blocker outlines that blocker as closes', async () => {
  const page = await openPage({ variant: 'waitcycle', path: '/#/map' });
  try {
    await page.eval(`store.estate.nodes['B-P-2'].blocked_by = [['A-P-2', 'closes']]`);
    await page.eval(`go({ item: 'B-P-2' })`);
    await waitFor(() => page.eval(`!!document.querySelector('#map .blk.bk[data-id="A-P-2"]')`), 'A-P-2 outlined');
    const style = JSON.parse(await page.eval(`(() => {
      const e = document.querySelector('#map .blk.bk[data-id="A-P-2"]');
      const s = getComputedStyle(e);
      return JSON.stringify([e.className.match(/bk-\\w+/)[0], s.outlineStyle, s.outlineColor, s.boxShadow]);
    })()`));
    const red = await page.eval(`(() => { const e = document.createElement('i'); e.style.color = 'var(--red)'; document.body.append(e); return getComputedStyle(e).color; })()`);
    assert.deepEqual(style.slice(0, 3), ['bk-closes', 'solid', red]);
    assert.notEqual(style[3], 'none');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});
