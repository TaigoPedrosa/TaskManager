import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const MIN = 60000;
const NOW = '2026-01-01T00:00:00+00:00';
const estate = () => ({
  meta: { estate: 'e', now: NOW, hash: 'h0', specs: ['S1'], wave: 1, total: 1 },
  nodes: {},
  runs: [],
  decisions: [],
});
const snapshot = { type: 'snapshot', re: 1, hash: 'h0', estate: estate(), windows: { timeline: { events: [], total: 0 } }, bodies: {} };

function open({ url = '/now', staticData, stubViews = true } = {}) {
  const clock = { t: Date.parse('2026-06-01T12:00:00Z') };
  const intervals = [];
  const page = loadPage({
    url,
    beforeScripts(w) {
      w.Date = class extends Date {
        static now() {
          return clock.t;
        }
      };
      w.setInterval = (fn, ms) => intervals.push({ fn, ms });
      if (staticData) w.STATIC_DATA = staticData;
    },
  });
  if (stubViews) page.run('globalThis.drawn = []; renderNow = renderStats = renderTimeline = () => { drawn.push(store.now()); };');
  return { page, clock, intervals, now: () => page.run('store.now()') };
}

function live(url) {
  const o = open({ url });
  o.page.socket.open();
  o.page.socket.message(snapshot);
  o.page.run('drawn.length = 0');
  return o;
}

test('a live page moves store.now() with the elapsed time since the frame that set meta.now', () => {
  const { clock, now } = live();
  const first = now();
  assert.equal(first, Date.parse(NOW));
  clock.t += 90000;
  assert.equal(now() - first, 90000);
});

test('an export keeps store.now() at meta.now', () => {
  const { clock, now } = open({ staticData: { estate: estate(), bodies: {}, events: { events: [] } } });
  const first = now();
  clock.t += 90000;
  assert.equal(now(), first);
});

for (const [view, range] of [['stats', 'stRange'], ['timeline', 'tlRange']]) {
  test(`the ${view} view redraws each minute with its preset window ending at the clock`, () => {
    const { page, clock, intervals } = live(`/${view}`);
    const end = () => page.run(`${range}(store.estate)[1]`);
    const before = end();
    const ticks = intervals.filter((i) => i.ms === MIN);
    assert.ok(ticks.length > 0);
    clock.t += MIN;
    ticks.forEach((i) => i.fn());
    assert.equal(end() - before, MIN);
    assert.equal(page.run('JSON.stringify(drawn)'), JSON.stringify([Date.parse(NOW) + MIN]));
  });

  test(`the ${view} view does not redraw on a custom window`, () => {
    const { page, clock, intervals } = live(`/${view}`);
    page.run(`${view === 'stats' ? 'ST' : 'TL'}.win = { p: 'custom', from: 0, to: 1 }`);
    clock.t += MIN;
    intervals.forEach((i) => i.fn());
    assert.equal(page.run('drawn.length'), 0);
  });
}

test('no redraw timer runs on another route or in an export', () => {
  const { page, clock, intervals } = live('/now');
  clock.t += MIN;
  intervals.forEach((i) => i.fn());
  assert.equal(page.run('drawn.length'), 0);
  assert.equal(open({ url: '/timeline', staticData: { estate: estate(), bodies: {}, events: { events: [] } } }).intervals.length, 0);
});

const full = seeded('full');
function drawn(url) {
  const o = open({ url, stubViews: false });
  o.clock.t = Date.parse(full.estate.meta.now);
  o.page.socket.open();
  o.page.socket.message({ type: 'snapshot', re: 1, hash: full.estate.meta.hash, estate: full.estate, windows: { timeline: { events: [], total: 0 } }, bodies: {} });
  o.page.flushFrames();
  return o;
}
const idle = (page, id, cls) => page.$(`[data-id="${id}"] ${cls}`).textContent.trim();

test('the Now board ages a decision card and drops a landing past a day with no new frame', () => {
  const { page, clock } = drawn('/now');
  const card = () => idle(page, 'decision-keep', '.l1 .mono.sec');
  const before = card();
  assert.ok(page.$('.col[data-col="landed"] [data-id="S1-P1-landed"]'));
  clock.t += 25 * 3600000;
  page.run('store.on && draw()');
  assert.notEqual(card(), before);
  assert.equal(card(), page.run('pnDur(store.now() - Date.parse(store.estate.decisions.find((d) => d.id === "decision-keep").raised))'));
  assert.ok(!page.$('.col[data-col="landed"] [data-id="S1-P1-landed"]'));
});

test('the Decisions ledger ages an open decision with no new frame', () => {
  const { page, clock } = drawn('/decisions');
  const age = () => idle(page, 'decision-keep', '.dtime');
  const before = age();
  clock.t += 3 * 3600000;
  page.run('draw()');
  assert.notEqual(age(), before);
  assert.equal(age(), page.run('pnDur(store.now() - Date.parse(store.estate.decisions.find((d) => d.id === "decision-keep").raised))'));
});

test('the timeline canvas moves the now line and an open run to the page clock with no new frame', () => {
  const estate = structuredClone(full.estate);
  const run = estate.runs.find((r) => r.end === null);
  const o = open({ url: '/timeline', stubViews: false });
  const t0 = Date.parse(estate.meta.now);
  o.clock.t = t0;
  o.page.socket.open();
  o.page.socket.message({ type: 'snapshot', re: 1, hash: estate.meta.hash, estate, windows: { timeline: { events: [], total: 0 } }, bodies: {} });
  o.page.run(`TL.win = { p: 'custom', from: ${Date.parse(run.start) - 1000}, to: ${t0 + 3 * MIN} }; draw()`);
  const paint = () => o.page.run('draw()');
  o.page.run("Object.defineProperty(document.createElement('div').constructor.prototype, 'clientWidth', { get: () => 1000, set() {} })");
  paint();
  const px = (sel, prop) => parseFloat(new RegExp(`${prop}:([-\\d.]+)px`).exec(o.page.$(sel).getAttribute('style'))[1]);
  const spot = () => ({ line: px('.nowline', 'left'), bar: px('.sp.run', 'width'), mark: o.page.$$('#tbrush i').reduce((sum, i) => sum + parseFloat(/width:([-\d.]+)px/.exec(i.getAttribute('style'))[1]), 0) });
  const before = spot();
  o.clock.t += MIN;
  paint();
  const after = spot();
  assert.ok(after.line > before.line);
  assert.ok(after.bar > before.bar);
  assert.ok(after.mark > before.mark);
});

test('a preset timeline window is asked of the store once, however the clock moves between draws', () => {
  const { page, clock } = drawn('/timeline');
  page.run('globalThis.asked = []; const ask = store.setWindow; store.setWindow = (n, w) => { asked.push(n); return ask(n, w); }; TL.asked = null;');
  for (let i = 0; i < 3; i += 1) {
    page.run('draw()');
    clock.t += MIN;
  }
  assert.equal(page.run('asked.length'), 1);
  page.run("TL.win = { p: '1h' }; draw()");
  assert.equal(page.run('asked.length'), 2);
});
