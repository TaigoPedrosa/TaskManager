import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;

async function openSpecs() {
  const page = await openPage({ variant: 'full', path: '/#/specs' });
  await waitFor(() => page.eval(`!!${q('.spcard')}`), 'the spec cards');
  return page;
}

const rgb = (hex) => {
  const n = parseInt(hex.slice(1), 16);
  return `rgb(${n >> 16}, ${(n >> 8) & 255}, ${n & 255})`;
};
const style = (page, sel, prop) => page.eval(`getComputedStyle(${q(sel)})[${JSON.stringify(prop)}]`);
const cardIds = (page) => page.eval(`${qa('.spcard')}.map((c) => [...c.querySelectorAll('.trow')].map((r) => r.getAttribute('data-id')))`);

test('every spec is one white card with a border, a radius and 12 px between cards', async () => {
  const page = await openSpecs();
  try {
    const specs = seeded('full').estate.meta.specs;
    const cards = await cardIds(page);
    assert.deepEqual(cards.map((c) => c[0]).sort(), [...specs].sort());
    assert.equal(await page.eval(`${qa('.sprows > *')}.every((e) => e.classList.contains('spcard'))`), true);
    const border = await page.eval(`getComputedStyle(document.documentElement).getPropertyValue('--border').trim()`);
    assert.equal(await style(page, '.spcard', 'backgroundColor'), 'rgb(255, 255, 255)');
    assert.equal(await style(page, '.spcard', 'borderTopWidth'), '1px');
    assert.equal(await style(page, '.spcard', 'borderTopColor'), rgb(border));
    assert.equal(await style(page, '.spcard', 'borderTopLeftRadius'), '8px');
    const gap = await page.eval(`(() => { const [a, b] = ${qa('.spcard')}; return b.getBoundingClientRect().top - a.getBoundingClientRect().bottom; })()`);
    assert.equal(gap, 12);
    assert.equal(await page.eval(`${qa('.spcard')}.every((c) => getComputedStyle(c.lastElementChild).borderBottomWidth === '0px')`), true);
  } finally {
    await page.close();
  }
});

test('a spec row reads on #F4F6F8 with a 13 px id and a plan row on the alt ground', async () => {
  const page = await openSpecs();
  try {
    const alt = await page.eval(`getComputedStyle(document.documentElement).getPropertyValue('--alt').trim()`);
    assert.equal(await style(page, '.trow.k-spec', 'backgroundColor'), rgb('#F4F6F8'));
    assert.equal(await style(page, '.trow.k-spec .nm .mono', 'fontSize'), '13px');
    assert.equal(await style(page, '.trow.k-plan', 'backgroundColor'), rgb(alt));
  } finally {
    await page.close();
  }
});

test('a spec opens and closes by click and by Enter inside its own card', async () => {
  const page = await openSpecs();
  try {
    const target = '.spcard:has(.trow[data-id="S2"]) [data-act="tog"][data-id="S2"]';
    const before = await cardIds(page);
    const s2 = before.findIndex((c) => c[0] === 'S2');
    assert.ok(before[s2].length > 1, 'S2 starts open');
    await page.click(target);
    const shut = await cardIds(page);
    assert.deepEqual(shut[s2], ['S2']);
    assert.deepEqual(shut.filter((_, i) => i !== s2), before.filter((_, i) => i !== s2));
    await page.eval(`${q(target)}.focus()`);
    await page.key('Enter');
    assert.deepEqual(await cardIds(page), before);
    await page.eval(`${q(target)}.focus()`);
    await page.key('Enter');
    assert.deepEqual((await cardIds(page))[s2], ['S2']);
  } finally {
    await page.close();
  }
});
