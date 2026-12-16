import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';
import { landingEstate } from './landing_estate.mjs';

const fixture = JSON.parse(fs.readFileSync(new URL('./fixtures/landing.json', import.meta.url), 'utf8'));
const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;
const texts = (page, sel) => page.eval(`${qa(sel)}.map((e) => e.textContent.trim())`);
const chartOf = (title) => `${qa('.chart')}.find((c) => c.querySelector('h3').firstChild.textContent === ${JSON.stringify(title)})`;
const tile = (page, label) => page.eval(`(() => { const t = ${qa('.tile')}.find((e) => [...e.querySelector('.tl').childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join('') === ${JSON.stringify(label)}); return { v: t.querySelector('.tv').textContent, t2: t.querySelector('.t2')?.textContent ?? null }; })()`);
const dur = (page, s) => page.eval(`stDurS(${s * 1000})`);

async function openData(data, route, ready) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const body = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  const page = await openPage({ html: body, path: route, width: 1440, height: 900 });
  await waitFor(() => page.eval(`!!${q(ready)}`), `the ${ready} element`);
  return page;
}

const openStats = (data) => openData(data, '/#/stats', '.statspage');
const openTimeline = (data) => openData(data, '/#/timeline', '.tile');

function withJob(shape = () => {}) {
  const d = structuredClone(seeded('full'));
  d.estate.meta.now = fixture.now;
  const job = structuredClone(fixture.job);
  shape(job);
  d.bodies['S1-P1-landed'].jobs = [job];
  return d;
}

const openJobs = (data) => openData(data, '/#/now?item=S1-P1-landed&tab=jobs', '#pbody .job');

test('the Landed, Landing time and Landings tiles show the figures of the landings in the window', async () => {
  const data = landingEstate('default');
  const page = await openStats(data);
  try {
    const landed = data.estate.runs.filter((r) => r.step === 'merge' && r.outcome === 'merged').length;
    assert.equal((await tile(page, 'Merged')).v, String(landed));
    const time = await tile(page, 'Merge time');
    assert.equal(time.v, await dur(page, fixture.expect.active));
    assert.equal(time.t2, `gate ${await dur(page, fixture.expect.gate)}`);
    const ended = data.estate.merges.filter((l) => l.ended_at);
    const won = ended.filter((l) => l.state === 'succeeded').length;
    const landings = await tile(page, 'Merges');
    assert.equal(landings.v, `${won} of ${ended.length}`);
    assert.equal(landings.t2.trim(), String(data.estate.merges.filter((l) => !l.ended_at).length));
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('the day chart draws a landing bar beside the agent stack on each day that holds a landing', async () => {
  const data = landingEstate('default');
  const page = await openStats(data);
  try {
    assert.ok(await page.eval(`${chartOf('Agent time')}.querySelectorAll('.vb.pair .c > i.ld').length`) > 0);
    assert.equal(await page.eval(`getComputedStyle(${q('.vb.pair .c > i.ld[style]')}).backgroundColor`), 'rgb(74, 93, 115)');
    assert.ok((await texts(page, `.chart .lg`)).some((t) => t.endsWith('Merge job')));
  } finally {
    await page.close();
  }
  const empty = await openStats(landingEstate('empty'));
  try {
    assert.equal(await empty.eval(`${qa('.vb.pair .c > i.ld[style]')}.length`), 0);
  } finally {
    await empty.close();
  }
});

test('Slowest landings draws each state with its icon, the parked and expired landings among them', async () => {
  const page = await openStats(landingEstate('default'));
  try {
    const rows = await page.eval(`[...${chartOf('Slowest merges')}.querySelectorAll('.hb')].map((r) => [r.dataset.id, r.querySelector('.ic').dataset.tip])`);
    assert.deepEqual([...new Set(rows.map((r) => r[1]))].sort(), ['expired', 'own defect', 'parked', 'succeeded']);
    assert.equal(rows.find((r) => r[1] === 'parked')[0], 'S1-P1-merging');
    assert.equal(rows.find((r) => r[1] === 'expired')[0], 'S1-P1-queued');
    assert.equal(rows.find((r) => r[1] === 'own defect')[0], 'S2-P-t');
  } finally {
    await page.close();
  }
});

test('Slowest checks lists the verification rows the landings ran with their runs and failures', async () => {
  const data = landingEstate('default');
  const page = await openStats(data);
  try {
    const rows = await page.eval(`[...${chartOf('Slowest checks')}.querySelectorAll('tr.click')].map((r) => [...r.children].map((c) => c.textContent.trim()))`);
    const nodes = [...new Set(data.estate.merges.filter((l) => l.rows.length).map((l) => l.node))].sort();
    assert.deepEqual(rows.map((r) => r[1]).sort(), nodes);
    const label = fixture.landing.rows[0].label;
    assert.ok(rows.every((r) => r[0] === label));
    const failing = data.estate.merges.filter((l) => l.rows.some((w) => !w.passed)).map((l) => l.node);
    assert.deepEqual(rows.filter((r) => r[4] !== '0').map((r) => r[1]), [...new Set(failing)]);
  } finally {
    await page.close();
  }
});

test('the Jobs tab draws a job\'s phases and parts, and a parked and an expired job in their own state', async () => {
  const done = await openJobs(withJob());
  try {
    assert.deepEqual(await page_figures(done), [['Active', await dur(done, fixture.expect.active)], ['Gate', await dur(done, fixture.expect.gate)], ['Lock', await dur(done, fixture.expect.lock)], ['Parked', await dur(done, fixture.expect.parked)]]);
    const parts = fixture.job.phases.flatMap((p) => p.parts.map((x) => x.name));
    assert.equal(await done.eval(`${qa('#pbody .job .jpt')}.length`), parts.length);
    assert.equal(await done.eval(`${qa('#pbody .job .jph')}.length`), fixture.job.phases.length);
    const seconds = fixture.job.phases.flatMap((x) => x.parts.map((y) => y.seconds));
    assert.deepEqual(await done.eval(`${qa('#pbody .job .jpt')}.map((r) => r.children[3].textContent)`), await Promise.all(seconds.map((s) => dur(done, s))));
    const spans = fixture.job.phases.map((x) => (Date.parse(x.ended_at) - Date.parse(x.started_at)) / 1000);
    assert.deepEqual(await done.eval(`${qa('#pbody .job .jph')}.map((r) => r.children[3].textContent)`), await Promise.all(spans.map((s) => dur(done, s))));
    const colours = await done.eval(`${qa('#pbody .job .jph .sw')}.map((e) => e.style.background)`);
    assert.equal(new Set(colours).size, new Set(fixture.job.phases.map((x) => x.step)).size);
    assert.ok(colours.every((c) => c.startsWith('var(--p-')));
    assert.equal(await done.eval(`${q('#pbody .job .jh .ic')}.dataset.tip`), 'succeeded');
  } finally {
    await done.close();
  }
  const parked = await openJobs(withJob((j) => { j.state = 'needs_agent'; j.ended_at = null; j.phases = j.phases.slice(0, 2); }));
  try {
    assert.equal(await parked.eval(`${q('#pbody .job .jh .ic')}.dataset.tip`), 'parked');
    assert.ok(await parked.eval(`${qa('#pbody .job .pbar i')}.some((i) => i.style.background.includes('--p-parked'))`));
  } finally {
    await parked.close();
  }
  const expired = await openJobs(withJob((j) => {
    j.state = 'expired';
    j.phases = j.phases.slice(0, 3);
    j.phases[2].ended_at = null;
    j.phases[2].outcome = null;
    j.ended_at = '2026-01-01T12:08:40Z';
  }));
  try {
    assert.equal(await expired.eval(`${q('#pbody .job .jh .ic')}.dataset.tip`), 'expired');
    assert.equal(await expired.eval(`${qa('#pbody .job .jph')}.at(-1).children[3].textContent`), '');
  } finally {
    await expired.close();
  }
});

const page_figures = (page) => page.eval(`${qa('#pbody .job .jf > span')}.map((s) => [s.children[0].textContent, s.children[1].textContent])`);

test('a timeline merge bar draws a band per phase and per parked stretch of its landing', async () => {
  const data = landingEstate('default');
  const landing = data.estate.merges.find((l) => l.node === 'S1-P3-t');
  const page = await openTimeline(data);
  try {
    const bar = '.sp[aria-label="S1-P3-t Merge"]';
    await waitFor(() => page.eval(`!!${q(bar)}`), 'the merge bar');
    const parked = landing.phases.filter((p) => p.outcome === 'needs_agent').length;
    assert.ok(parked > 0);
    assert.equal(await page.eval(`${qa(`${bar} .band`)}.length`), landing.phases.length + parked);
    assert.equal(await page.eval(`${qa(`${bar} .band`)}.filter((b) => b.getAttribute('style').includes('var(--p-parked)')).length`), parked);
    assert.equal(await page.eval(`${qa('.sp[aria-label="S1-P3-t Implement"] .band')}.length`), 0);
    assert.ok((await page.eval(`${q(bar)}.dataset.tip`)).includes(landing.id));
  } finally {
    await page.close();
  }
});

test('the Wall time tile shows the median of the level the chart selects', async () => {
  const page = await openStats(landingEstate('default'));
  try {
    const med = await page.eval(`(() => { const [from, to] = stRange(store.estate); const F = figures({ from, to }, {}, store.estate); return ['task', 'plan', 'spec'].map((k) => { ST.level = k; return pnDur(mdlMedian(stWallTop(F.wall, store.estate).map((x) => x.v))); }); })()`);
    for (const [i, kind] of ['task', 'plan', 'spec'].entries()) {
      await page.click(`#wall [data-st="level"][data-k="${kind}"]`);
      assert.equal((await tile(page, 'Wall time')).v, med[i]);
      assert.deepEqual(await page.eval(`${qa('#wall [data-st="level"]')}.filter((b) => b.getAttribute('aria-checked') === 'true').map((b) => b.dataset.k)`), [kind]);
    }
  } finally {
    await page.close();
  }
});
