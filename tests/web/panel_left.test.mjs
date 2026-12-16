import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const rect = (page, sel) => page.eval(`(() => { const r = ${q(sel)}.getBoundingClientRect(); return { left: r.left, right: r.right, width: r.width }; })()`);
const route = (page) => page.eval('JSON.stringify(route)').then(JSON.parse);

async function open(path, { variant = 'full', width = 1440 } = {}) {
  return openPage({ variant, path, width });
}

const drag = (page, from, to) =>
  page.eval(`(() => {
    document.getElementById('pgrab').dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, clientX: ${from} }));
    window.dispatchEvent(new PointerEvent('pointermove', { clientX: ${to} }));
    window.dispatchEvent(new PointerEvent('pointerup', { clientX: ${to} }));
  })()`);
const key = (page, k) => page.eval(`document.getElementById('pgrab').dispatchEvent(new KeyboardEvent('keydown', { key: ${JSON.stringify(k)}, bubbles: true }))`);

test('the panel sits at the left edge with its grip on the right edge and resizes by drag and arrow keys within 420 px and 80 % of the window', async () => {
  const page = await open('/#/now?item=S1-P1-ready');
  try {
    const p = await rect(page, '#panel');
    const g = await rect(page, '#pgrab');
    assert.equal(p.left, 0);
    assert.ok(Math.abs((g.left + g.right) / 2 - p.right) <= 1, `${g.left}..${g.right} vs ${p.right}`);
    await drag(page, 640, 700);
    assert.equal((await rect(page, '#panel')).width, 700);
    await drag(page, 700, 100);
    assert.equal((await rect(page, '#panel')).width, 420);
    await drag(page, 420, 1400);
    assert.equal((await rect(page, '#panel')).width, 1152);
    await drag(page, 1152, 700);
    await key(page, 'ArrowRight');
    assert.equal((await rect(page, '#panel')).width, 724);
    await key(page, 'ArrowLeft');
    await key(page, 'ArrowLeft');
    assert.equal((await rect(page, '#panel')).width, 676);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('with a card open another card opens in the panel, a click on the dimmed board outside a card keeps it open, and the close button and Escape close it', async () => {
  const page = await open('/#/now?item=S1-P1-ready');
  try {
    await page.click('.card[data-id="S1-P1-landed"]');
    await waitFor(() => page.eval(`route.item === 'S1-P1-landed'`), 'the second card in the panel');
    assert.equal(await page.eval(`getComputedStyle(${q('#scrim')}).display`), 'block');
    await page.click('#ahead .hd .grow');
    assert.equal((await route(page)).item, 'S1-P1-landed');
    assert.equal(await page.eval(`document.body.classList.contains('docked')`), true);
    await page.click('#panel [data-act="close"]');
    await waitFor(() => page.eval(`!route.item`), 'the close button');
    await page.click('.card[data-id="S1-P1-landed"]');
    await waitFor(() => page.eval(`route.item === 'S1-P1-landed'`), 'the card to reopen');
    await page.key('Escape');
    await waitFor(() => page.eval(`!route.item`), 'Escape');
    assert.equal(await page.eval(`document.body.classList.contains('docked')`), false);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('on Now the opened card leaves its column 16 px right of the panel behind a spacer the panel wide plus 12 px, and closing returns the scroll', async () => {
  const page = await open('/#/now');
  try {
    await page.eval(`${q('.card[data-id="S1-P1-implementing"]')}.scrollIntoView({ block: 'center', inline: 'center' })`);
    const before = await page.eval(`${q('#board')}.scrollLeft`);
    await page.click('.card[data-id="S1-P1-implementing"]');
    await waitFor(() => page.eval(`route.item === 'S1-P1-implementing' && ${q('.col[data-col="implement"]')}.getBoundingClientRect().left > 600`), 'the board to clear the panel');
    const p = await rect(page, '#panel');
    const col = await rect(page, '.col[data-col="implement"]');
    assert.ok(Math.abs(col.left - (p.right + 16)) <= 1, `${col.left} vs ${p.right + 16}`);
    assert.ok(Math.abs((await rect(page, '#board .push')).width - p.width) <= 1);
    assert.equal(await page.eval(`${q('#board .push')}.nextElementSibling.id`), 'cols');
    await page.click('#panel [data-act="close"]');
    await waitFor(() => page.eval(`!document.querySelector('#board .push')`), 'the spacer to go');
    assert.equal(await page.eval(`${q('#board')}.scrollLeft`), before);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('on Timeline an event hand-placed under the panel scrolls the canvas until its mark is right of the panel', async () => {
  const data = structuredClone(seeded('full'));
  const target = data.events.events[0];
  target.t = new Date(Date.parse(data.estate.meta.now) - 12 * 3600000).toISOString();
  const page = await openPage({ data, path: '/#/timeline', width: 1440 });
  try {
    await page.eval(`TL.zoom = 4; draw(); const sc = document.getElementById('tscroll'); sc.scrollLeft = sc.scrollWidth; TL.left = sc.scrollLeft`);
    assert.ok((await page.eval(`document.getElementById('tscroll').scrollLeft`)) > 1000);
    await page.eval(`go({ item: ${JSON.stringify(target.id)} })`);
    await waitFor(() => page.eval(`!!document.querySelector('.selline')`), 'the selected event mark');
    const p = await rect(page, '#panel');
    const mark = await rect(page, '.selline');
    const canvas = await rect(page, '#tscroll');
    assert.ok(mark.left >= p.right + 24, `${mark.left} >= ${p.right + 24}`);
    assert.ok(mark.left <= canvas.right - 40, `${mark.left} <= ${canvas.right - 40}`);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('resizing the panel then redrawing keeps the now columns where they were', async () => {
  const page = await open('/#/now?item=S1-P1-landed');
  try {
    await waitFor(() => page.eval(`${q('#board')}.scrollLeft > 0`), 'the board to scroll');
    await key(page, 'ArrowRight');
    const colLeft = () => page.eval(`${q('.col[data-col="done"]')}.getBoundingClientRect().left`);
    const before = await colLeft();
    await page.eval('draw()');
    assert.equal(await colLeft(), before);
  } finally {
    await page.close();
  }
});
