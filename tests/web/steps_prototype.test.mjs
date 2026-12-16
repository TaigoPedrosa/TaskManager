import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { openPage, waitFor } from './browser.mjs';

const design = (name) => readFileSync(new URL(`../../design/${name}.dc.html`, import.meta.url), 'utf8');

async function withPage(name, fn) {
  const page = await openPage({ html: design(name), path: '/#/map' });
  try {
    await waitFor(() => page.eval(`document.querySelectorAll('#map .blk').length > 0`), `${name} map blocks`);
    return await fn(page);
  } finally {
    await page.close();
  }
}

const blocks = (page) => page.eval(`[...document.querySelectorAll('#map .blk.stepblk')].map((b) => b.dataset.row).sort()`);

test("the timeline prototype's map draws the same step blocks as the map prototype", async () => {
  const [fromMap, fromTimeline] = [await withPage('map', blocks), await withPage('timeline', blocks)];
  for (const row of ['S2-Q-FIX', 'S2-Q-REVIEW', 'S2-REVIEW']) assert.ok(fromMap.includes(row), `map prototype draws ${row}`);
  assert.deepEqual(fromTimeline, fromMap);
});

const planned = `(() => {
  const lum = (c) => {
    const [r, g, b] = c.match(/[\\d.]+/g).slice(0, 3).map((v) => { const x = v / 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const bg = (el) => { for (let e = el; e; e = e.parentElement) { const c = getComputedStyle(e).backgroundColor; if (c !== 'rgba(0, 0, 0, 0)' && !c.endsWith(', 0)')) return c; } return 'rgb(255, 255, 255)'; };
  return [...document.querySelectorAll('#map .stepblk .mapcell.planned')].map((cell) => {
    const [a, b] = [lum(getComputedStyle(cell).color), lum(bg(cell))].sort((x, y) => y - x);
    return { block: cell.closest('.stepblk').dataset.row, ratio: (a + 0.05) / (b + 0.05) };
  });
})()`;

for (const name of ['map', 'timeline']) {
  test(`a planned step cell's text meets 4.5 to 1 against its cell`, async () => {
    const cells = await withPage(name, (page) => page.eval(planned));
    assert.ok(cells.length > 0, `${name} prototype draws step cells`);
    for (const c of cells) assert.ok(c.ratio >= 4.5, `${name} ${c.block}: ${c.ratio.toFixed(2)}`);
    assert.ok(cells.some((c) => c.block === 'S1-REVIEW'), 'the planned S1 review cell is measured');
  });
}

for (const name of ['map', 'timeline']) {
  test('selecting a step block outlines only that block', async () => {
    await withPage(name, async (page) => {
      await page.click('[data-row="S2-Q-FIX"]');
      const sel = () => page.eval(`[...document.querySelectorAll('#map .stepblk.sel')].map((b) => b.dataset.row)`);
      await waitFor(async () => (await sel()).length > 0, `${name} selected step block`);
      assert.deepEqual(await sel(), ['S2-Q-FIX']);
    });
  });
}
