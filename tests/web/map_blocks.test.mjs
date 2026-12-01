import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';

const boxes = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#map .blk, #map .mapplan, #map .mapcard')].map((e) => [e.dataset.id, e.getBoundingClientRect().toJSON()]))`);
const outlined = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#map .bk')].map((e) => [e.dataset.id, e.className.match(/bk-\\w+/)[0], getComputedStyle(e).outlineStyle, getComputedStyle(e).outlineColor]))`).then(JSON.parse);
const select = async (page, id) => {
  await page.eval(`go({ item: ${JSON.stringify(id)} })`);
  await waitFor(() => page.eval(`!!document.querySelector('#map .blk.sel[data-id=${JSON.stringify(id)}]')`), `${id} selected`);
};

for (const width of [1440, 375]) {
  test(`at ${width} selecting a blocked task outlines each blocker by kind and moves nothing`, async () => {
    const page = await openPage({ variant: 'full', path: '/#/map', width });
    try {
      assert.deepEqual(await outlined(page), []);
      const before = await boxes(page);
      await select(page, 'S1-P2-inherited');
      const [one] = await outlined(page);
      assert.deepEqual(one.slice(0, 3), ['S1-P1-implementing', 'bk-inherited', 'dashed']);
      assert.equal(await boxes(page), before);
      await select(page, 'S1-P1-overlap');
      const [two] = await outlined(page);
      assert.deepEqual(two.slice(0, 3), ['S1-P1-implementing', 'bk-overlap', 'dotted']);
      assert.notEqual(one[3], '');
      assert.equal(await boxes(page), before);
      await select(page, 'S1-P1-blocked');
      assert.deepEqual((await outlined(page)).map((o) => o.slice(1, 3)), [['bk-edge', 'solid']]);
      await select(page, 'S1-P1-ready');
      assert.deepEqual(await outlined(page), []);
      assert.deepEqual(page.errors, []);
    } finally {
      await page.close();
    }
  });
}

test('a blocker hidden by a filter is not outlined, and a plan blocker outlines its column header', async () => {
  const page = await openPage({ variant: 'full', path: '/#/map' });
  try {
    await select(page, 'S1-P1-blocked');
    await page.eval(`MAP.f['st:blocked'] = true; draw()`);
    await waitFor(() => page.eval(`!document.querySelector('#map .blk[data-id="S1-P1-implementing"]')`), 'filter applied');
    assert.deepEqual(await outlined(page), []);
    await page.eval(`MAP.f = {}; store.estate.nodes['S1-P1-blocked'].blocked_by = [['S1-P2', 'chain']]; draw()`);
    await waitFor(() => page.eval(`!!document.querySelector('#map .mapplan.bk')`), 'plan outlined');
    assert.deepEqual((await outlined(page)).map((o) => o.slice(0, 3)), [['S1-P2', 'bk-chain', 'dashed']]);
    const held = await page.eval(`(() => { const e = document.createElement('i'); e.style.color = 'var(--held)'; document.body.append(e); return getComputedStyle(e).color; })()`);
    assert.equal((await outlined(page))[0][3], held);
  } finally {
    await page.close();
  }
});
