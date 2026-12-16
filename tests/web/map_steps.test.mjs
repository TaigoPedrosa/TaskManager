import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { exportedFull } from './estates.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const blocks = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#map .stepblk')].map((b) => ({
  row: b.dataset.row, id: b.dataset.id, step: b.dataset.step, cls: b.className, label: b.querySelector('.mono')?.textContent,
  cells: b.querySelectorAll('.mapcell').length, left: b.style.left, top: b.style.top, height: b.style.height,
  col: [...document.querySelectorAll('#mhead .mapplan')].filter((h) => parseFloat(h.style.left) <= parseFloat(b.style.left)).pop().dataset.id,
})))`).then(JSON.parse);
const heads = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#mhead .mapplan')].map((h) => h.dataset.id))`).then(JSON.parse);
const redraw = async (page, js) => {
  await page.eval(`${js}; draw()`);
};

test('the tasks depth draws a plan own review and fix as one block per step kind beside its tasks', async () => {
  const page = await openPage({ variant: 'full', path: '/#/map' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#map .stepblk')`), 'step blocks');
    const bs = await blocks(page);
    const q = bs.filter((b) => b.col === 'S2-Q');
    assert.deepEqual(q.map((b) => [b.row, b.id, b.step, b.label]), [
      ['S2-Q-REVIEW', 'S2-Q', 'review', 'REVIEW'],
      ['S2-Q-FIX', 'S2-Q', 'fix', 'FIX'],
    ]);
    assert.equal(q[0].cells, 2);
    assert.equal(q[1].cells, 1);
    const E = await page.eval(`JSON.stringify(ownSteps(store.estate.nodes['S2-Q']).map((r) => [r.id, 'tint-' + stateKey(stepRowState(r))]))`).then(JSON.parse);
    E.forEach(([id, tint]) => assert.ok(bs.find((b) => b.row === id).cls.includes(tint), `${id} is tinted ${tint}`));
    assert.equal(await page.eval(`!!document.querySelector('#map .blk:not(.stepblk)[data-id="S2-Q-t"]')`), true, 'the task block stays beside them');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a spec with plans gets its own column after them, headed by the spec, with its review and merge marker', async () => {
  const page = await openPage({ variant: 'full', path: '/#/map' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#map .stepblk')`), 'step blocks');
    const hs = await heads(page);
    assert.ok(hs.indexOf('S2') > hs.indexOf('S2-Q'), 'the spec column follows its plans');
    const own = (await blocks(page)).filter((b) => b.col === 'S2');
    assert.deepEqual(own.map((b) => [b.row, b.cls.includes('tint-review')]), [['S2-REVIEW', true]]);
    const merge = await page.eval(`(() => { const m = [...document.querySelectorAll('#map .mapmerge')].find((e) => e.style.left === [...document.querySelectorAll('#mhead .mapplan')].find((h) => h.dataset.id === 'S2').style.left); return m && m.dataset.tip; })()`);
    assert.equal(merge, 'merges at wave 30');
  } finally {
    await page.close();
  }
});

test('a spec without plans draws its step rows in its own column beside its tasks (hand-written document)', async () => {
  const data = structuredClone(seeded('full'));
  const nodes = data.estate.nodes;
  nodes.S2.children = ['S2-Z'];
  nodes['S2-Z'] = { ...nodes['S2-Q-t'], id: 'S2-Z', parent: 'S2', sched: [[3, 'implement', 'done']], status: 'DONE', deps: [], dependents: [] };
  nodes.S2.sched = [[4, 'review', 'planned']];
  data.estate.runs = data.estate.runs.filter((r) => r.node !== 'S2');
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = await openPage({ html: `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`, path: '/#/map' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#map .stepblk[data-row="S2-REVIEW"]')`), 'the spec review block');
    const b = (await blocks(page)).find((x) => x.row === 'S2-REVIEW');
    assert.equal(b.col, 'S2');
    assert.ok(b.cls.includes('tint-pending') || b.cls.includes('tint-queued') || b.cls.includes('tint-done'));
    assert.equal(await page.eval(`!!document.querySelector('#map .blk[data-id="S2-Z"]')`), true);
  } finally {
    await page.close();
  }
});

test('the plans depth draws a container own review and fix steps among its wave icons', async () => {
  const page = await openPage({ variant: 'full', path: '/#/map' });
  try {
    await redraw(page, `MAP.depth = 'plans'`);
    await waitFor(() => page.eval(`!document.querySelector('#map .stepblk') && !!document.querySelector('#map .mapwave')`), 'plans depth');
    const waves = await page.eval(`JSON.stringify([...document.querySelectorAll('#map .mapwave')].map((w) => [w.style.left, w.style.top, w.children.length]))`).then(JSON.parse);
    const E = await page.eval(`JSON.stringify(store.estate.nodes['S2-Q'].sched.filter((x) => x[1] !== 'merge').map((x) => x[0]))`).then(JSON.parse);
    const tops = new Set(waves.map((w) => w[1]));
    E.forEach((w) => assert.ok(tops.has(`${64 + (w - 1) * 24 + 5}px`), `wave ${w} has an icon`));
    const s2 = await page.eval(`store.estate.nodes.S2.sched[0][0]`);
    assert.ok(tops.has(`${64 + (s2 - 1) * 24 + 5}px`));
  } finally {
    await page.close();
  }
});

test('filters keep a column whose only match is a step row and the spec column by plan and spec', async () => {
  const page = await openPage({ variant: 'full', path: '/#/map' });
  try {
    await redraw(page, `MAP.f = { 'st:running': true }`);
    assert.ok((await heads(page)).includes('S2'), 'S2-REVIEW runs');
    await redraw(page, `MAP.f = { 'pl:S2-Q': true }`);
    const hs = await heads(page);
    assert.deepEqual(hs, ['S2-Q']);
    assert.equal((await blocks(page)).length, 2);
    await redraw(page, `MAP.f = { 'sp:S1': true }`);
    assert.ok(!(await heads(page)).includes('S2'));
    await redraw(page, `MAP.f = { 'st:done': true, 'pl:S2-Q': true }`);
    assert.equal((await blocks(page)).length, 2, 'a done plan keeps its step blocks');
  } finally {
    await page.close();
  }
});

test('selecting a step block marks only that block selected', async () => {
  const page = await openPage({ variant: 'full', path: '/#/map' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#map .stepblk')`), 'step blocks');
    assert.equal(await page.eval(`store.estate.nodes['S2-Q-REVIEW']`), undefined);
    await page.eval(`document.querySelector('#map .stepblk[data-row="S2-Q-FIX"]').click()`);
    await waitFor(() => page.eval(`route.item === 'S2-Q'`), 'the container is open');
    await waitFor(() => page.eval(`[...document.querySelectorAll('#map .stepblk.sel')].map((b) => b.dataset.row).join() === 'S2-Q-FIX'`), 'only the clicked step block is selected');
    assert.equal(await page.eval(`document.querySelector('#map .stepblk[data-row="S2-REVIEW"]').classList.contains('sel')`), false);
    await page.eval(`go({ item: 'S2' })`);
    await waitFor(() => page.eval(`document.querySelector('#map .stepblk[data-row="S2-REVIEW"]').classList.contains('sel')`), 'the spec review is selected');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('an exported estate draws the same step blocks', async () => {
  const page = await openPage({ html: exportedFull(), path: '/#/map' });
  try {
    await waitFor(() => page.eval(`!!document.querySelector('#map .stepblk')`), 'step blocks');
    const rows = (await blocks(page)).map((b) => b.row);
    assert.ok(rows.includes('S2-Q-REVIEW') && rows.includes('S2-Q-FIX'));
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});
