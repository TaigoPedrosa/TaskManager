import { test } from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

async function open(data, item) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: `/#/timeline${item ? `?item=${item}` : ''}`, width: 1440, height: 900 });
}

const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;
const laneIds = (page) => page.eval(`${qa('.lane')}.map((l) => [l.className, l.querySelector('.trunc').dataset.tip.split('\\n')[0], l.querySelectorAll('.sp:not(.agg)').length])`);
const check = (page, key) =>
  page.eval(`(() => { const b = document.querySelector('[data-fk="${key}"]'); b.checked = true; b.dispatchEvent(new Event('change', { bubbles: true })); })()`);

function modelOf(data) {
  const ctx = vm.createContext({ store: { estate: data.estate, now: () => Date.parse(data.estate.meta.now) }, console });
  vm.runInContext(`${readFileSync(new URL('../../src/taskmanager/web/static/js/model.js', import.meta.url), 'utf8')}\nthis.lanes = lanes;`, ctx);
  return ctx;
}

const WIN = (data) => ({ from: Date.parse(data.estate.meta.now) - 864e5, to: Date.parse(data.estate.meta.now) });

test('lanes puts a container own step lanes after its children, one per step kind, and keeps merge runs on the group lane', () => {
  const data = seeded('full');
  const out = JSON.parse(JSON.stringify(modelOf(data).lanes(WIN(data), {}, data.estate).lanes));
  const at = out.findIndex((l) => l.id === 'S2-Q');
  assert.deepEqual(out.slice(at, at + 4).map((l) => l.id), ['S2-Q', 'S2-Q-t', 'S2-Q-REVIEW', 'S2-Q-FIX']);
  const [group, , review, fix] = out.slice(at, at + 4);
  assert.deepEqual(group.runs.map((r) => r.step), ['merge']);
  assert.equal(group.grp, true);
  assert.deepEqual([review.of, review.step, review.depth, review.grp, review.runs.length], ['S2-Q', 'review', group.depth + 1, false, 2]);
  assert.deepEqual([fix.of, fix.step, fix.runs.length], ['S2-Q', 'fix', 1]);
  assert.ok(!out.some((l) => l.id === 'S2-Q-t' && l.of));
});

test('a step filter keeps only the matching step lanes and a harness filter drops lanes whose runs ran elsewhere', () => {
  const data = seeded('full');
  const m = modelOf(data);
  const ids = (f) => JSON.parse(JSON.stringify(m.lanes(WIN(data), f, data.estate).lanes)).map((l) => l.id);
  assert.ok(ids({ k: ['fix'] }).includes('S2-Q-FIX'));
  assert.ok(!ids({ k: ['fix'] }).includes('S2-Q-REVIEW'));
  assert.ok(!ids({ h: ['no-such-harness'] }).some((id) => id.startsWith('S2-Q-')));
});

test('no node holds a step lane id', () => {
  const data = seeded('full');
  assert.equal(data.estate.nodes['S2-Q-REVIEW'], undefined);
  assert.equal(data.estate.nodes['S2-Q-FIX'], undefined);
});

test('the timeline draws S2-Q review and fix lanes under its group lane and S2 running review', async () => {
  const page = await open(seeded('full'));
  try {
    assert.deepEqual(page.errors, []);
    const ls = await laneIds(page);
    const at = ls.findIndex((l) => l[1] === 'S2-Q');
    assert.deepEqual(ls.slice(at + 1, at + 4).map((l) => [l[0].includes('step'), l[1], l[2]]), [[false, 'S2-Q-t', 2], [true, 'S2-Q-REVIEW', 2], [true, 'S2-Q-FIX', 1]]);
    const labels = await page.eval(`${qa('.lane.step[data-of="S2-Q"] .trunc')}.map((e) => e.textContent.trim())`);
    assert.deepEqual(labels, ['REVIEW', 'FIX']);
    const s2 = await page.eval(`${qa('.lane.step[data-of="S2"]')}.map((l) => [l.dataset.step, l.querySelectorAll('.sp.run').length])`);
    assert.deepEqual(s2, [['review', 1]]);
    const tip = await page.eval(`document.querySelector('.lane.step[data-of="S2-Q"][data-step="review"] .trunc').dataset.tip`);
    assert.ok(tip.startsWith('S2-Q-REVIEW\n'));
  } finally {
    await page.close();
  }
});

test('a step lane label opens its container and a bar opens its run event', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    await page.click('.lane.step[data-of="S2-Q"][data-step="review"] .trunc');
    assert.equal(await page.eval('route.item'), 'S2-Q');
    const ends = data.estate.runs.filter((r) => r.node === 'S2-Q' && r.step === 'review').map((r) => r.end_ev);
    await page.eval('go({ item: null }); 0');
    const first = await page.eval(`document.querySelector('.lane.step[data-of="S2-Q"][data-step="review"] .sp').dataset.id`);
    assert.ok(ends.includes(first));
    await page.eval(`document.querySelector('.lane.step[data-of="S2-Q"][data-step="review"] .sp').click(); 0`);
    assert.equal(await page.eval('route.item'), first);
  } finally {
    await page.close();
  }
});

test('a selected review run lights its step lane and not the container group lane', async () => {
  const data = seeded('full');
  const run = data.estate.runs.find((r) => r.node === 'S2-Q' && r.step === 'review' && r.round === 1);
  const page = await open(data, run.start_ev);
  try {
    await waitFor(() => page.eval(`${qa('.lane.step.sel')}.length === 1`), 'the selected step lane');
    assert.deepEqual(await page.eval(`${qa('.lane.sel')}.map((l) => l.dataset.step || l.querySelector('.trunc').textContent.trim())`), ['review']);
    assert.equal(await page.eval(`${qa('.lane.step.sel')}[0].dataset.of`), 'S2-Q');
  } finally {
    await page.close();
  }
});

test('the minimap draws step lane runs and the Step filter on Fix keeps only the FIX lane', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    const all = await page.eval(`document.querySelectorAll('#tbrush .mini i').length`);
    const lanes = await laneIds(page);
    const bars = lanes.filter((l) => !l[0].includes('grp')).reduce((n, l) => n + l[2], 0);
    assert.equal(all, bars);
    await page.click('[data-act="filter"]');
    await check(page, 'k:fix');
    await waitFor(() => page.eval(`!document.querySelector('.lane.step[data-step="review"]')`), 'the REVIEW lane to drop');
    assert.deepEqual(await page.eval(`${qa('.lane.step')}.map((l) => l.dataset.of + l.dataset.step)`), ['S2-Qfix']);
  } finally {
    await page.close();
  }
});
