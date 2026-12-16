import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;
const chartOf = (id) => q(`#${id}`);
const control = (id, w) => `${q(`#${id} [data-st="width"][data-w="${w}"]`)}`;

async function openData(data, { width = 1440, height = 900 } = {}) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  const opened = await openPage({ html: page, path: '/#/stats', width, height });
  await waitFor(() => opened.eval(`!!${q('.statspage')}`), 'the stats page');
  return opened;
}

const withInvestigate = () => {
  const data = structuredClone(seeded('full'));
  const now = Date.parse(data.estate.meta.now);
  const base = data.estate.runs.find((r) => r.step === 'implement' && r.end);
  data.estate.runs.push({
    ...base, id: 'r-inv', step: 'investigate', round: 1, outcome: 'complete', start_ev: 's-inv', end_ev: 'e-inv',
    start: new Date(now - 3 * 3600000).toISOString(), end: new Date(now - 2 * 3600000).toISOString(),
  });
  return data;
};

const widthOf = (page, id) => page.eval(`${q(`#${id} [role="radio"][aria-checked="true"]`)}.getAttribute('data-w')`);
const columns = (page, sel) => page.eval(`${qa(sel)}.length`);
const draw30 = (page) => page.eval(`(() => { ST.win = { p: '30d' }; draw(); })()`);
const expected = (page, width) => page.eval(`(() => { const F = figures({ from: stRange(store.estate)[0], to: stRange(store.estate)[1] }, {}, store.estate); return buckets(F.a, F.end, ${JSON.stringify(width)}).length; })()`);

test('seven tiles share one row at 1440 px and wrap four then three at 1000 px, with no Waiting on you tile', async () => {
  const page = await openData(seeded('full'));
  try {
    const tops = () => page.eval(`${qa('.tile')}.map((t) => Math.round(t.getBoundingClientRect().top))`);
    assert.equal((await tops()).length, 7);
    assert.equal(new Set(await tops()).size, 1);
    assert.ok(!(await page.eval(`${qa('.tile .tl')}.some((t) => t.textContent.includes('Waiting on you'))`)));
    await page.resize(1000, 900);
    const wrapped = await tops();
    assert.equal(new Set(wrapped.slice(0, 4)).size, 1);
    assert.equal(new Set(wrapped.slice(4)).size, 1);
    assert.notEqual(wrapped[0], wrapped[4]);
    const keys = await page.eval(`(() => { const F = figures({ from: stRange(store.estate)[0], to: stRange(store.estate)[1] }, {}, store.estate); return ['open', 'longest', 'byDayStep', 'landDay', 'landingMsDay', 'days'].filter((k) => k in F); })()`);
    assert.deepEqual(keys, []);
  } finally {
    await page.close();
  }
});

test('the Merged tile draws one bar per bucket of the Merged chart width', async () => {
  const page = await openData(seeded('full'));
  try {
    const bars = () => page.eval(`${qa('.tile')}[0].querySelectorAll('.tg i').length`);
    assert.equal(await bars(), await expected(page, '1d'));
    await page.click('#merged [data-w="6h"]');
    assert.equal(await widthOf(page, 'merged'), '6h');
    assert.equal(await bars(), await expected(page, '6h'));
  } finally {
    await page.close();
  }
});

test('one Agent time card holds the width control, the columns, a divider and Aggregate, and the old charts are gone', async () => {
  const page = await openData(seeded('full'));
  try {
    const card = chartOf('agent');
    assert.equal(await page.eval(`${card}.querySelector('h3').firstChild.textContent`), 'Agent time');
    assert.deepEqual(await page.eval(`${qa('#agent .seg button')}.map((b) => [b.textContent, b.getAttribute('aria-checked')])`), [['30m', 'false'], ['1h', 'false'], ['6h', 'false'], ['1d', 'true']]);
    assert.equal(await columns(page, '#agent .vb .c'), await expected(page, '1d'));
    assert.equal(await columns(page, '#agent [role="separator"]'), 1);
    const titles = await page.eval(`${qa('.chart h3')}.map((h) => h.firstChild.textContent)`);
    assert.ok(titles.includes('Aggregate'));
    assert.ok(!titles.includes('Agent time per day') && !titles.includes('Where agent time goes'));
    const ran = await page.eval(`Object.keys(figures({ from: stRange(store.estate)[0], to: stRange(store.estate)[1] }, {}, store.estate).byStep).length`);
    assert.equal(await columns(page, '#agent .hb'), ran);
  } finally {
    await page.close();
  }
});

test('choosing a width by click, Enter and Space redraws the whole window, and a refused width changes nothing', async () => {
  const page = await openData(seeded('full'));
  try {
    await draw30(page);
    await page.click('#agent [data-w="6h"]');
    assert.equal(await columns(page, '#agent .vb .c'), await expected(page, '6h'));
    assert.ok((await columns(page, '#agent .vb .c')) > 14, 'more than the last 14 days');
    await page.eval(`${control('agent', '1d')}.focus()`);
    await page.key('Enter');
    assert.equal(await widthOf(page, 'agent'), '1d');
    assert.equal(await columns(page, '#agent .vb .c'), await expected(page, '1d'));
    await page.eval(`${control('agent', '6h')}.focus()`);
    await page.key(' ');
    assert.equal(await widthOf(page, 'agent'), '6h');
    assert.equal(await page.eval(`${control('agent', '30m')}.getAttribute('aria-disabled')`), 'true');
    await page.click('#agent [data-w="30m"]');
    assert.equal(await widthOf(page, 'agent'), '6h');
    assert.equal(await page.eval(`ST.widths.agent`), '6h');
    assert.equal(await columns(page, '#agent .vb .c'), await expected(page, '6h'));
  } finally {
    await page.close();
  }
});

test('arrow keys move the width choice and its focus', async () => {
  const page = await openData(seeded('full'));
  try {
    await draw30(page);
    await page.click('#agent [data-w="6h"]');
    const allowed = await page.eval(`${qa('#agent [data-st="width"]')}.filter((b) => b.getAttribute('aria-disabled') !== 'true').map((b) => b.getAttribute('data-w'))`);
    assert.ok(allowed.length > 1);
    const at = allowed.indexOf('6h');
    await page.key('ArrowRight');
    assert.equal(await widthOf(page, 'agent'), allowed[(at + 1) % allowed.length]);
    assert.equal(await page.eval(`document.activeElement.getAttribute('data-w')`), allowed[(at + 1) % allowed.length]);
    await page.key('ArrowLeft');
    await page.key('ArrowLeft');
    assert.equal(await widthOf(page, 'agent'), allowed[(at - 1 + allowed.length) % allowed.length]);
  } finally {
    await page.close();
  }
});

test('a window that refuses the chosen width draws at the narrowest allowed wider one and keeps the choice', async () => {
  const page = await openData(seeded('full'));
  try {
    await page.eval(`(() => { ST.win = { p: '1d' }; ST.widths.agent = '30m'; draw(); })()`);
    assert.equal(await widthOf(page, 'agent'), '30m');
    await draw30(page);
    assert.equal(await widthOf(page, 'agent'), '6h');
    assert.equal(await page.eval(`ST.widths.agent`), '30m');
    assert.equal(await columns(page, '#agent .vb .c'), await expected(page, '6h'));
    await page.eval(`(() => { ST.win = { p: '1d' }; draw(); })()`);
    assert.equal(await widthOf(page, 'agent'), '30m');
    await page.eval(`(() => { draw(); })()`);
    assert.equal(await widthOf(page, 'agent'), '30m');
  } finally {
    await page.close();
  }
});

test('columns fill the width with a gap of 2, 1 or 0 px, the axis carries at most 14 labels and each tip names its bucket', async () => {
  const page = await openData(seeded('full'));
  try {
    const gap = () => page.eval(`getComputedStyle(${q('#agent .vb')}).columnGap`);
    const span = () => page.eval(`(() => { const v = ${q('#agent .vb')}.getBoundingClientRect(); const c = ${qa('#agent .vb .c')}; return Math.round(c.at(-1).getBoundingClientRect().right - c[0].getBoundingClientRect().left) - Math.round(v.width); })()`);
    assert.equal(await gap(), '2px');
    assert.ok(Math.abs(await span()) <= 1, 'the columns fill the chart');
    await page.eval(`(() => { ST.win = { p: '1d' }; ST.widths.agent = '30m'; draw(); })()`);
    assert.equal(await gap(), '1px');
    await page.eval(`(() => { ST.win = { p: '7d' }; ST.widths.agent = '1h'; draw(); })()`);
    assert.equal(await gap(), '0px');
    const labels = await page.eval(`${qa('#agent .vx span')}.map((s) => s.textContent)`);
    assert.ok(labels.length > 0 && labels.length <= 14);
    assert.ok(labels.every((l) => /^\d\d:\d\d$|^[A-Z][a-z]{2} \d+$/.test(l)), labels.join());
    await page.eval(`(() => { ST.win = { p: '7d' }; ST.widths.agent = '1d'; draw(); })()`);
    assert.ok((await page.eval(`${qa('#agent .vx span')}.map((s) => s.textContent)`)).every((l) => /^[A-Z][a-z]{2} \d+$/.test(l)));
    const tip = await page.eval(`${q('#agent .vb .c')}.getAttribute('data-tip')`);
    assert.match(tip, /^[A-Z][a-z]{2} \d+ \d\d:\d\d – [A-Z][a-z]{2} \d+ \d\d:\d\d\n/);
    assert.ok(tip.includes('Implement ') && tip.includes('Merge job '), tip);
    await draw30(page);
    assert.ok((await columns(page, '#agent .vx span')) <= 14);
    assert.ok((await columns(page, '#merged .vx span')) <= 7);
  } finally {
    await page.close();
  }
});

test('Merged has its own width control and prints a bar count above the bar at 14 buckets or fewer', async () => {
  const page = await openData(seeded('full'));
  try {
    assert.equal(await widthOf(page, 'merged'), '1d');
    assert.equal(await widthOf(page, 'agent'), '1d');
    const bars = await page.eval(`${qa('#merged .vb .c')}.filter((c) => c.querySelector('i')).length`);
    assert.ok(bars > 0);
    assert.equal(await columns(page, '#merged .vb .c b'), bars);
    await page.eval(`(() => { ST.win = { p: '30d' }; draw(); })()`);
    assert.equal(await columns(page, '#merged .vb .c b'), 0);
    const tipped = await page.eval(`${qa('#merged .vb .c')}.some((c) => /\\n[1-9]\\d* merged$/.test(c.getAttribute('data-tip')))`);
    assert.ok(tipped, 'a bucket tip carries the count');
    await page.click('#merged [data-w="6h"]');
    assert.equal(await widthOf(page, 'merged'), '6h');
    assert.equal(await widthOf(page, 'agent'), '1d');
  } finally {
    await page.close();
  }
});

test('with an investigate run in the window the Step filter offers it and the tile, Aggregate and columns sum to one value', async () => {
  const page = await openData(withInvestigate());
  try {
    assert.ok(await page.eval(`stGroups(store.estate).find(([g]) => g === 'Step')[1].some(([, label]) => label === 'Investigate')`));
    const sums = await page.eval(`(() => {
      const F = figures({ from: stRange(store.estate)[0], to: stRange(store.estate)[1] }, {}, store.estate);
      const sum = (xs) => xs.reduce((a, b) => a + b, 0);
      return {
        tile: ${qa('.tile .tv')}[4].textContent, agent: F.agent, pn: pnDur(F.agent),
        stack: sum(Object.values(F.byStep).map((v) => v[0])),
        columns: sum(F.byBucketStep('1d').flatMap((b) => Object.values(b.by))),
        investigate: !!F.byStep.investigate,
      };
    })()`);
    assert.ok(sums.investigate);
    assert.equal(sums.tile, sums.pn);
    assert.equal(sums.stack, sums.agent);
    assert.equal(sums.columns, sums.agent);
    assert.equal(await page.eval(`${qa('#agent .hb .hlab')}.some((e) => e.textContent.trim() === 'Investigate')`), true);
    assert.equal(await page.eval(`${qa('.tile')}[4].querySelectorAll('.stack i').length`), await page.eval(`Object.keys(figures({ from: stRange(store.estate)[0], to: stRange(store.estate)[1] }, {}, store.estate).byStep).length`));
    assert.equal(await page.eval(`(() => { ST.f['k:investigate'] = true; draw(); return ${qa('#agent .hb')}.length; })()`), 1);
  } finally {
    await page.close();
  }
});
