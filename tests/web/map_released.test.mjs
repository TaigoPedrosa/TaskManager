import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';

test('selecting a task that starts past a released hold outlines the holder as released, dotted in red', async () => {
  const page = await openPage({ variant: 'released', path: '/#/map' });
  try {
    await page.eval(`go({ item: 'S1-P1-second' })`);
    await waitFor(() => page.eval(`!!document.querySelector('#map .blk.bk[data-id="S1-P1-first"]')`), 'S1-P1-first outlined');
    const style = JSON.parse(await page.eval(`(() => {
      const e = document.querySelector('#map .blk.bk[data-id="S1-P1-first"]');
      const s = getComputedStyle(e);
      return JSON.stringify([e.className.match(/bk-\\w+/)[0], s.outlineStyle, s.outlineColor]);
    })()`));
    const red = await page.eval(`(() => { const e = document.createElement('i'); e.style.color = 'var(--red)'; document.body.append(e); return getComputedStyle(e).color; })()`);
    assert.deepEqual(style, ['bk-released', 'dotted', red]);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('the panel names the released hold and its cycle on the blocker chip', async () => {
  const page = await openPage({ variant: 'released', path: '/#/map' });
  try {
    await page.eval(`go({ item: 'S1-P1-second' })`);
    await waitFor(() => page.eval(`!!document.querySelector('#panel [data-blocker="released"]')`), 'released chip');
    const tip = await page.eval(`document.querySelector('#panel [data-blocker="released"]').dataset.tip`);
    assert.equal(tip, 'hold on S1-P1-first (core:report.py) released: wait cycle S1-P1-second -> S1-P1-first -> S1-P1-second');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});
