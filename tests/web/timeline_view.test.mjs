import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded, withLandedRuns } from './seeded.mjs';
import { landingEstate } from './landing_estate.mjs';

async function open(data, { width = 1440, height = 900, item } = {}) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: `/#/timeline${item ? `?item=${item}` : ''}`, width, height });
}

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;
const texts = (page, sel) => page.eval(`${qa(sel)}.map((e) => e.textContent.trim())`);
const count = (page, sel) => page.eval(`document.querySelectorAll(${JSON.stringify(sel)}).length`);
const route = (page) => page.eval('JSON.stringify(route)').then(JSON.parse);
const logWindows = (page) =>
  page.eval(`globalThis.log = []; const s = store.setWindow; store.setWindow = (n, w) => { log.push([n, w]); return s(n, w); }; 0`);
const settled = (page, want) => waitFor(() => page.eval(`log.length >= ${want}`), 'the window request');
const check = (page, key, on = true) =>
  page.eval(`(() => { const b = ${q(`[data-fk="${key}"]`)}; b.checked = ${on}; b.dispatchEvent(new Event('change', { bubbles: true })); })()`);
const tiles = (page) => texts(page, '.tile .tv');
const wait = (page, expr, what) => waitFor(() => page.eval(expr), what);

async function pick(page, preset) {
  await page.click('[data-act="win"]');
  await page.click(`.pop [data-preset="${preset}"]`);
}

async function custom(page, from, to) {
  await page.click('[data-act="win"]');
  await page.eval(`(() => {
    const at = (t) => { const d = new Date(t); const p = (n) => String(n).padStart(2, '0'); return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes()); };
    const e = document.querySelector('.pop [data-range]');
    e.value = at(${from}) + ' - ' + at(${to});
    e.dispatchEvent(new Event('input', { bubbles: true }));
  })()`);
  await page.click('.pop [data-apply]');
}

const nowOf = (data) => Date.parse(data.estate.meta.now);

test('the page holds a window picker, a filter, three tiles, the events and the canvas with its brush', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    assert.deepEqual(page.errors, []);
    assert.equal((await texts(page, '[data-act="win"]'))[0], 'Past day');
    assert.equal(await count(page, '[data-act="filter"]'), 1);
    assert.deepEqual(await texts(page, '.tile .tl'), ['Agent time', 'Idle', 'Parallelism']);
    const inDay = data.events.events.filter((e) => Date.parse(e.t) >= nowOf(data) - 864e5);
    assert.equal(await count(page, '#tleft .erow'), inDay.length);
    assert.deepEqual(await page.eval(`${qa('#tleft .erow')}.map((r) => r.dataset.id)`), inDay.map((e) => e.id));
    assert.equal((await texts(page, '.lh'))[0], `Events${inDay.length}`);
    assert.ok((await count(page, '.sp:not(.agg)')) > 0);
    assert.equal(await count(page, '#tbrush .win'), 1);
    assert.equal(await count(page, '[data-act="zoom"]'), 3);
  } finally {
    await page.close();
  }
});

test('the canvas groups its lanes spec, then plan, then task, with a mark for each wave', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    const got = await page.eval(`JSON.stringify(${qa('.lane')}.map((l) => [l.querySelector('[data-act="open"]').dataset.id, parseInt(l.querySelector('.ll').style.paddingLeft), l.classList.contains('grp')]))`);
    const want = JSON.parse(await page.eval(`JSON.stringify(lanes({ from: ${nowOf(data) - 864e5}, to: ${nowOf(data)} }).lanes.map((l) => [l.of || l.id, 12 + l.depth * 14, l.grp]))`));
    assert.deepEqual(JSON.parse(got), want);
    assert.ok(want.some(([, pad, grp]) => grp && pad === 12) && want.some(([, pad, grp]) => grp && pad === 26) && want.some(([, , grp]) => !grp));
    const waves = new Set(data.estate.runs.map((r) => r.wave).filter(Boolean));
    assert.equal(await count(page, '.wmark'), waves.size);
    assert.ok((await count(page, '.taxis [data-tip^="wave "] svg')) > 0);
    assert.ok((await count(page, '.sp.agg')) > 0);
    assert.equal(await count(page, '.nowline'), 1);
  } finally {
    await page.close();
  }
});

test('choosing a preset or a custom range asks the store for that window', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    await logWindows(page);
    await pick(page, '1h');
    await settled(page, 1);
    assert.deepEqual(await page.eval('log'), [['timeline', { from: new Date(nowOf(data) - 36e5).toISOString(), to: null, types: [], specs: [] }]]);
    assert.equal((await texts(page, '[data-act="win"]'))[0], 'Past hour');
    const from = nowOf(data) - 3 * 864e5;
    const to = nowOf(data) - 2 * 864e5;
    await custom(page, from, to);
    await settled(page, 2);
    const [, frame] = (await page.eval('log'))[1];
    assert.equal(frame.to, new Date(Math.floor(to / 6e4) * 6e4).toISOString());
    assert.equal(frame.from, new Date(Math.floor(from / 6e4) * 6e4).toISOString());
    assert.match((await texts(page, '[data-act="win"]'))[0], / – /);
  } finally {
    await page.close();
  }
});

test('a custom window with no events says so on the list and the canvas', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    await custom(page, nowOf(data) - 3 * 864e5, nowOf(data) - 2 * 864e5);
    await wait(page, `${qa('#tleft .erow')}.length === 0`, 'an empty list');
    assert.match((await texts(page, '#tleft .empty'))[0], /^No events from /);
    assert.match((await texts(page, '#tscroll .empty'))[0], /^No steps from /);
    assert.equal(await count(page, '.lane'), 0);
    assert.equal(await count(page, '.lh .n'), 0);
    assert.deepEqual(await tiles(page), ['0s', '1d 0h', '—']);
  } finally {
    await page.close();
  }
});

test('an estate with nothing in it shows the empty list and canvas', async () => {
  const page = await open(seeded('empty'));
  try {
    assert.equal(await count(page, '#tleft .erow'), seeded('empty').events.events.length);
    assert.match((await texts(page, '#tscroll .empty'))[0], /^No steps from /);
    assert.equal(await count(page, '.lane'), 0);
    assert.equal(await count(page, '#tbrush .win'), 0);
    assert.equal((await tiles(page))[0], '0s');
    assert.equal((await tiles(page))[2], '—');
  } finally {
    await page.close();
  }
});

test('filtering by event type or spec asks the store, and a filter nothing matches empties both panes', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    await logWindows(page);
    await page.click('[data-act="filter"]');
    await check(page, 'e:notes');
    await check(page, 'sp:S1');
    await settled(page, 2);
    const [, frame] = (await page.eval('log')).at(-1);
    assert.deepEqual([frame.types, frame.specs], [['notes'], ['S1']]);
    assert.deepEqual(await texts(page, '.chip.filt'), ['Event typeNotes', 'SpecS1']);
    await check(page, 'e:notes', false);
    await check(page, 'sp:S1', false);
    await check(page, 'sp:OLD');
    await check(page, 'pl:S1-P1');
    await wait(page, `${qa('#tleft .erow')}.length === 0`, 'a list nothing matches');
    assert.match((await texts(page, '#tleft .empty'))[0], /^No events from /);
    assert.match((await texts(page, '#tscroll .empty'))[0], /^No steps from /);
    await page.click('.chip.filt button');
    await wait(page, `${qa('.chip.filt')}.length === 1`, 'one chip left');
    await page.click('[data-act="filter"]');
    await page.click('[data-clear]');
    await wait(page, `${qa('.chip.filt')}.length === 0 && ${qa('#tleft .erow')}.length > 0`, 'the filters cleared');
  } finally {
    await page.close();
  }
});

test('the plan, harness and step filters narrow the events and the lanes', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    const all = await count(page, '#tleft .erow');
    const lanes0 = await count(page, '.lane');
    await page.click('[data-act="filter"]');
    await check(page, 'k:review');
    const reviews = await count(page, '#tleft .erow');
    assert.ok(reviews > 0 && reviews < all);
    assert.ok((await count(page, '.lane')) < lanes0);
    const runIds = new Set(data.estate.runs.filter((r) => r.step === 'review').map((r) => r.id));
    assert.ok((await page.eval(`${qa('#tleft .erow')}.every((r) => ${JSON.stringify([...data.events.events.filter((e) => runIds.has(e.run)).map((e) => e.id)])}.includes(r.dataset.id))`)));
    await check(page, 'k:review', false);
    await check(page, 'pl:S1-P1');
    assert.ok((await count(page, '#tleft .erow')) < all);
    await check(page, 'pl:S1-P1', false);
    await check(page, 'h:claude-code');
    assert.ok((await count(page, '#tleft .erow')) > 0);
  } finally {
    await page.close();
  }
});

test('an event opens its item on a click and on Enter', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    const [first, second] = await page.eval(`${qa('#tleft .erow')}.map((r) => r.dataset.id)`);
    await page.click(`#tleft .erow[data-id="${first}"]`);
    assert.equal((await route(page)).item, first);
    assert.equal(await count(page, '#tleft .erow.sel'), 1);
    assert.equal(await count(page, '.selline'), 1);
    await page.eval(`${q(`#tleft .erow[data-id="${second}"]`)}.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))`);
    assert.equal((await route(page)).item, second);
  } finally {
    await page.close();
  }
});

test('a run bar and a lane label open their item, the bar through store.event when no window holds it', async () => {
  const data = seeded('full');
  const span = (r) => Date.parse(r.end) - Date.parse(r.start);
  const run = data.estate.runs.filter((r) => r.end).reduce((a, b) => (span(b) > span(a) ? b : a));
  const start = Date.parse(run.start);
  const page = await open(data);
  try {
    await page.eval(`globalThis.asked = []; const e = store.event; store.event = (id) => { asked.push(id); return e(id); }; TL.win = { p: 'custom', from: ${start - 1}, to: ${start + Math.floor(span(run) / 2)} }; draw(); 0`);
    await wait(page, `${qa(`.sp[data-id="${run.end_ev}"]`)}.length === 1`, 'the run bar');
    assert.equal(await page.eval(`${qa('#tleft .erow')}.some((r) => r.dataset.id === ${JSON.stringify(run.end_ev)})`), false);
    await page.click(`.sp[data-id="${run.end_ev}"]`);
    assert.equal((await route(page)).item, run.end_ev);
    await wait(page, `asked.includes(${JSON.stringify(run.end_ev)})`, 'the store.event call');
    await wait(page, `${q('#pbody')}.textContent.length > 0`, 'the event in the panel');
    await page.eval('go({ item: null }); 0');
    await page.click(`.lane [data-act="open"][data-id="${run.node}"]`);
    assert.equal((await route(page)).item, run.node);
  } finally {
    await page.close();
  }
});

test('the selected event marks its run bar and its lane', async () => {
  const data = seeded('full');
  const run = data.estate.runs.find((r) => r.end);
  const page = await open(data, { item: run.start_ev });
  try {
    await wait(page, `${qa('.sp.sel')}.length === 1`, 'the selected bar');
    assert.equal(await page.eval(`${q('.sp.sel')}.dataset.id`), run.end_ev);
    assert.equal(await count(page, '.lane.sel'), 1);
    assert.equal(await count(page, '.selline'), 1);
  } finally {
    await page.close();
  }
});

test('zoom in, out and fit stretch the canvas and never change the figures', async () => {
  const page = await open(seeded('full'), { height: 1200 });
  try {
    const figures = await tiles(page);
    const width = () => page.eval('document.getElementById("tscroll").scrollWidth');
    const w1 = await width();
    await page.click('[data-act="zoom"][data-k="in"]');
    const w2 = await width();
    assert.ok(w2 > w1 * 1.5);
    await page.click('[data-act="zoom"][data-k="in"]');
    assert.ok((await width()) > w2 * 1.5);
    assert.deepEqual(await tiles(page), figures);
    await page.click('[data-act="zoom"][data-k="out"]');
    assert.equal(await width(), w2);
    await page.click('[data-act="zoom"][data-k="fit"]');
    assert.equal(await width(), w1);
    await page.click('[data-act="zoom"][data-k="out"]');
    assert.equal(await width(), w1);
    assert.deepEqual(await tiles(page), figures);
  } finally {
    await page.close();
  }
});

test('the brush window spans the visible share of the canvas and a click on the overview scrolls it', async () => {
  const page = await open(seeded('full'), { height: 1200 });
  try {
    const share = () => page.eval(`(() => { const sc = document.getElementById('tscroll'), win = ${q('#tbrush .win')}, br = ${q('#tbrush')};
      return [win.offsetWidth / br.clientWidth, (sc.clientWidth - 200) / (sc.scrollWidth - 200), win.offsetLeft / br.clientWidth, sc.scrollLeft / (sc.scrollWidth - 200)]; })()`);
    const [w0, v0] = await share();
    assert.ok(Math.abs(w0 - v0) < 0.01 && w0 > 0.95);
    await page.click('[data-act="zoom"][data-k="in"]');
    await page.click('[data-act="zoom"][data-k="in"]');
    await waitFor(async () => { const [, , l, s] = await share(); return Math.abs(l - s) < 0.01; }, 'the brush to follow the scroll');
    const [w1, v1] = await share();
    assert.ok(Math.abs(w1 - v1) < 0.01 && w1 < 0.3);
    await page.eval(`(() => { const mini = ${q('#tbrush .mini')}, r = mini.getBoundingClientRect();
      mini.dispatchEvent(new PointerEvent('pointerdown', { clientX: r.left + 1, bubbles: true })); })()`);
    await wait(page, `document.getElementById('tscroll').scrollLeft === 0`, 'the overview click');
    await waitFor(async () => (await share())[2] < 0.01, 'the brush window at the start');
  } finally {
    await page.close();
  }
});

test('ctrl and the wheel zoom the canvas, a plain wheel does not', async () => {
  const page = await open(seeded('full'));
  try {
    const wheel = (ctrl) => page.eval(`(() => { const sc = document.getElementById('tscroll'); const w = sc.scrollWidth;
      sc.dispatchEvent(new WheelEvent('wheel', { deltaY: -100, ctrlKey: ${ctrl}, clientX: 600, bubbles: true, cancelable: true })); return w; })()`);
    const w = await wheel(false);
    assert.equal(await page.eval('document.getElementById("tscroll").scrollWidth'), w);
    await wheel(true);
    assert.ok((await page.eval('document.getElementById("tscroll").scrollWidth')) > w * 1.15);
  } finally {
    await page.close();
  }
});

test('an archived spec keeps its runs on the canvas', async () => {
  const data = structuredClone(seeded('full'));
  const runs = data.estate.runs.filter((r) => r.node.startsWith('OLD'));
  assert.ok(runs.length);
  const page = await open(data);
  try {
    const labels = await page.eval(`${qa('.lane [data-act="open"]')}.map((b) => b.dataset.id)`);
    for (const id of new Set(runs.map((r) => r.node))) assert.ok(labels.includes(id), id);
    assert.equal(await count(page, '.sp:not(.agg)'), data.estate.runs.length);
  } finally {
    await page.close();
  }
});

test('a window over 5000 events lists what was sent, shows the total and scrolls inside the list', async () => {
  const data = structuredClone(seeded('full'));
  const base = data.events.events[0];
  const extra = Array.from({ length: 5100 }, (_, i) => ({ ...base, id: `x${i}`, node: null }));
  data.events.events.unshift(...extra);
  const inDay = data.events.events.length;
  const page = await open(data);
  try {
    assert.equal(await count(page, '#tleft .erow'), 5000);
    assert.equal((await texts(page, '.lh .n'))[0], String(inDay));
    assert.equal(await page.eval('store.windows.timeline.total'), inDay);
    const box = await page.eval(`(() => { const lb = ${q('.lb')}; return [lb.scrollHeight > lb.clientHeight, document.body.scrollHeight <= innerHeight, getComputedStyle(lb).overflowY]; })()`);
    assert.deepEqual(box, [true, true, 'auto']);
  } finally {
    await page.close();
  }
});

test('an event the window holds from before the range now drawn is left off the list and its count', async () => {
  const data = seeded('full');
  const page = await open(data);
  try {
    const before = await count(page, '#tleft .erow');
    const old = new Date(nowOf(data) - 3 * 864e5).toISOString();
    await page.eval(`(() => { const w = store.windows.timeline; w.events.push({ ...w.events[0], id: 'old1', t: ${JSON.stringify(old)} }); w.total += 1; draw(); })()`);
    assert.equal(await count(page, '#tleft .erow'), before);
    assert.equal((await texts(page, '.lh .n'))[0], String(before));
  } finally {
    await page.close();
  }
});

test('an overflowing estate keeps every lane in a canvas that scrolls inside the page', async () => {
  const data = withLandedRuns(seeded('overflow'), 22);
  const page = await open(data);
  try {
    assert.deepEqual(page.errors, []);
    const want = await page.eval(`lanes({ from: ${nowOf(data) - 864e5}, to: ${nowOf(data)} }).lanes.length`);
    assert.ok(want >= 22);
    assert.equal(await count(page, '.lane'), want);
    assert.equal(await page.eval(`${q('#tscroll')}.scrollHeight`) >= 44 + want * 28, true);
    assert.equal(await page.eval('document.body.scrollHeight <= innerHeight'), true);
  } finally {
    await page.close();
  }
});

test('the left column, tiles, rules and bars are laid out as drawn', async () => {
  const page = await open(seeded('full'));
  try {
    const m = await page.eval(`(() => { const r = (s) => document.querySelector(s).getBoundingClientRect(); const cs = (s, p) => getComputedStyle(document.querySelector(s))[p];
      const t = [...document.querySelectorAll('.tile')].map((e) => e.getBoundingClientRect());
      return { left: r('#tleft').width, brush: r('#tbrush').height, tiles: t.map((x) => [x.width, x.height]), sameRow: new Set(t.map((x) => x.top)).size,
        axis: cs('.taxis', 'position'), label: cs('.lane .ll', 'position'), bar: r('.sp:not(.agg)').height, agg: r('.sp.agg').height, lane: r('.lane').height,
        run: cs('.nowline', 'borderLeftWidth'), mono: cs('.lane .ll', 'fontFamily').includes('JBM'), erow: r('.erow').height }; })()`);
    assert.equal(m.left, 460);
    assert.equal(m.brush, 56);
    assert.equal(m.sameRow, 1);
    assert.ok(m.tiles.every(([w, h]) => h === 112 && Math.abs(w - m.tiles[0][0]) < 1));
    assert.deepEqual([m.axis, m.label], ['sticky', 'sticky']);
    assert.deepEqual([m.bar, m.agg, m.lane, m.erow], [14, 4, 28, 32]);
    assert.equal(m.run, '2px');
    assert.ok(m.mono);
  } finally {
    await page.close();
  }
});

test('the Agent time tile leaves out the landing phases inside a merge run', async () => {
  const data = landingEstate('default');
  const now = nowOf(data);
  const phases = data.estate.merges.flatMap((l) => l.phases.map((p) => ({ node: l.node, s: Date.parse(p.started_at), e: p.ended_at ? Date.parse(p.ended_at) : Date.parse(p.started_at) })));
  const runs = data.estate.runs.map((r) => ({ node: r.node, s: Date.parse(r.start), e: r.end ? Date.parse(r.end) : now }));
  const inside = (r) => phases.filter((p) => p.node === r.node).reduce((a, p) => a + Math.max(0, Math.min(r.e, p.e) - Math.max(r.s, p.s)), 0);
  const want = runs.filter((r) => r.e >= now - 864e5).reduce((a, r) => a + (Math.min(r.e, now) - Math.max(r.s, now - 864e5)) - inside({ ...r, s: Math.max(r.s, now - 864e5) }), 0);
  const page = await open(data);
  try {
    assert.equal((await tiles(page))[0], await page.eval(`pnDur(${want})`));
    assert.ok(phases.length > 0 && want < runs.reduce((a, r) => a + (r.e - r.s), 0));
  } finally {
    await page.close();
  }
});

test('a merge bar draws one band segment per phase and parked stretch of its landing and its tip adds active, gate and parked time', async () => {
  const data = landingEstate('default');
  const landing = data.estate.merges.find((l) => l.node === 'S1-P3-t');
  const page = await open(data);
  try {
    const bar = '.sp[aria-label="S1-P3-t Merge"]';
    await wait(page, `!!${q(bar)}`, 'the merge bar');
    const gaps = landing.phases.filter((p) => p.outcome === 'needs_agent').length;
    assert.ok(gaps > 0);
    assert.equal(await count(page, `${bar} .band`), landing.phases.length + gaps);
    const want = await page.eval(`(() => { const l = mdlLanding(${JSON.stringify(landing)}, store.now()); return [${JSON.stringify(landing.id)}, 'Active ' + stDurS(l.active), 'Gate ' + stDurS(l.gate), 'Parked ' + stDurS(l.parked)]; })()`);
    const tip = await page.eval(`${q(bar)}.dataset.tip`);
    assert.ok(tip.includes(want[0]) && tip.includes(want[1]) && tip.includes(want[2]), tip);
    const colours = await page.eval(`${qa(`${bar} .band`)}.map((b) => b.getAttribute('style'))`);
    assert.equal(colours.filter((c) => c.includes('var(--p-parked)')).length, gaps);
    assert.equal(await count(page, '.sp[aria-label="S1-P3-t Implement"] .band'), 0);
  } finally {
    await page.close();
  }
});

test('the event list draws a defer with the Deferred icon', async () => {
  const data = seeded('full');
  const defer = data.events.events.find((e) => e.cmd === 'task defer' && e.node === 'FIN-P-d');
  const page = await open(data);
  try {
    assert.equal(await count(page, `#tleft .erow[data-id="${defer.id}"] .st-deferred`), 1);
  } finally {
    await page.close();
  }
});
