import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { openPage, waitFor } from './browser.mjs';
import { exportedFull } from './estates.mjs';
import { seeded } from './seeded.mjs';

let current = null;
const ctx = vm.createContext({ store: { now: () => Date.parse(current.meta.now) } });
vm.runInContext(fs.readFileSync(new URL('../../src/taskmanager/web/static/js/model.js', import.meta.url), 'utf8'), ctx);
const j = (x) => JSON.parse(JSON.stringify(x));

const T0 = Date.parse('2026-03-10T00:00:00.000Z');
const MIN = 60000;
const at = (min) => new Date(T0 + min * MIN).toISOString();
const ALL = { from: T0, to: T0 + 600 * MIN };

const node = (id, kind, parent, children, status, sched = [], extra = {}) => ({ id, kind, status, parent, children, deps: [], review: false, fix: false, merge: null, sched, findings_open: 0, verify_failing: 0, ...extra });
const run = (n, step, round, s, e, outcome) => ({ node: n, step, round, start: at(s), end: e === null ? null : at(e), outcome, harness: 'claude', model: 'sonnet', tier: 'standard', wave: 1 });

function estate(nodes, runs) {
  return (current = { meta: { now: at(600), wave: 7, specs: nodes.filter((n) => !n.parent).map((n) => n.id) }, nodes: Object.fromEntries(nodes.map((n) => [n.id, n])), runs, decisions: [], merges: [] });
}
const wall = (E, win = ALL, filters = {}) => j(vm.runInContext('figures', ctx)(win, filters, E).wall);
const byId = (w, id) => w.find((x) => x.id === id);

// A hand-written document: the seed holds no failed, abandoned or twice-reviewed node.
function document_() {
  return estate(
    [
      node('S', 'spec', null, ['P'], 'READY'),
      node('P', 'plan', 'S', ['a', 'run', 'bad', 'gone'], 'READY', [[5, 'review', 'done'], [6, 'fix', 'done'], [7, 'review', 'done'], [8, 'merge', 'done']]),
      node('a', 'task', 'P', [], 'DONE', [[1, 'implement', 'done'], [2, 'merge', 'done']]),
      node('run', 'task', 'P', [], 'IMPLEMENTING', [[1, 'implement', 'done']]),
      node('bad', 'task', 'P', [], 'FAILED', [[1, 'implement', 'done']]),
      node('gone', 'task', 'P', [], 'ABANDONED', [[1, 'implement', 'done']]),
      node('Z', 'spec', null, ['zt'], 'READY'),
      node('zt', 'task', 'Z', [], 'IMPLEMENTING', [[1, 'implement', 'done']]),
      node('late', 'spec', null, ['lt'], 'READY'),
      node('lt', 'task', 'late', [], 'DONE', [[1, 'implement', 'done']]),
    ],
    [
      run('a', 'implement', 1, 10, 40, 'complete'),
      run('a', 'merge', 1, 50, 60, 'merged'),
      run('run', 'implement', 1, 20, 50, 'complete'),
      run('bad', 'implement', 1, 30, 45, 'complete'),
      run('gone', 'implement', 1, 25, 55, 'complete'),
      run('P', 'review', 1, 100, 120, 'changes'),
      run('P', 'fix', 1, 130, 140, 'complete'),
      run('P', 'review', 2, 150, 160, 'approve'),
      run('P', 'merge', 1, 170, 180, 'merged'),
      run('zt', 'implement', 1, 15, null, 'running'),
      run('lt', 'implement', 1, 300, 310, 'complete'),
    ],
  );
}

test('wall measures a merged task from its first run to its merge end, split by step with the gaps as waits', () => {
  const w = wall(document_());
  assert.deepEqual(byId(w, 'a'), { id: 'a', of: null, kind: 'task', step: null, parent: 'P', v: 50 * MIN, end: 'merged', segs: [['implement', 30 * MIN], ['wait', 10 * MIN], ['merge', 10 * MIN]] });
});

test('wall starts a plan at its first task run with a leading tasks segment', () => {
  const p = byId(wall(document_()), 'P');
  assert.equal(p.v, 170 * MIN);
  assert.equal(p.end, 'merged');
  assert.deepEqual(p.segs[0], ['tasks', 90 * MIN]);
  assert.deepEqual(p.segs.at(-1), ['merge', 10 * MIN]);
});

test('wall ends a running task in a wait up to now and reads a failed one to now', () => {
  const w = wall(document_());
  assert.deepEqual(j(byId(w, 'run')), { id: 'run', of: null, kind: 'task', step: null, parent: 'P', v: 580 * MIN, end: 'running', segs: [['implement', 30 * MIN], ['wait', 550 * MIN]] });
  assert.deepEqual([byId(w, 'bad').end, byId(w, 'bad').v], ['failed', 570 * MIN]);
  assert.deepEqual(byId(w, 'zt').segs, [['implement', 585 * MIN]]);
});

test('a container with no own run in the window has segments summing to its wall time', () => {
  const z = byId(wall(document_()), 'Z');
  assert.deepEqual(z.segs, [['tasks', z.v]]);
});

test('wall reads an abandoned node as exited at its last run', () => {
  const g = byId(wall(document_()), 'gone');
  assert.deepEqual([g.end, g.v, g.segs], ['exited', 30 * MIN, [['implement', 30 * MIN]]]);
});

test('wall spans both review rounds of a plan with the fix gap as a wait and reads merged once every instance is done', () => {
  const w = wall(document_());
  assert.deepEqual(byId(w, 'P-REVIEW'), { id: 'P-REVIEW', of: 'P', kind: 'step', step: 'review', parent: 'P', v: 60 * MIN, end: 'merged', segs: [['review', 20 * MIN], ['wait', 30 * MIN], ['review', 10 * MIN]] });
  assert.deepEqual([byId(w, 'P-FIX').v, byId(w, 'P-FIX').end], [10 * MIN, 'merged']);
});

test('wall reads a step row with a planned round as running to now', () => {
  const E = document_();
  E.nodes.P.sched = [[5, 'review', 'done'], [6, 'fix', 'planned'], [7, 'review', 'planned']];
  const row = byId(wall(E), 'P-REVIEW');
  assert.equal(row.end, 'running');
  assert.deepEqual(row.segs.at(-1), ['wait', 440 * MIN]);
});

test('wall parents a task to its plan, a task of a planless spec to the spec, a plan to its spec and a step row to its container', () => {
  const w = wall(document_());
  assert.deepEqual(['a', 'zt', 'P', 'P-REVIEW'].map((id) => byId(w, id).parent), ['P', 'Z', 'S', 'P']);
  assert.equal(byId(w, 'P-REVIEW').of, 'P');
  assert.equal(byId(w, 'a').of, null);
});

test('wall lists only the nodes and step rows with a run in the window and holds no lead or median', () => {
  const E = document_();
  const F = vm.runInContext('figures', ctx)({ from: T0 + 290 * MIN, to: T0 + 320 * MIN }, {}, E);
  assert.deepEqual(j(F.wall.map((x) => x.id)).sort(), ['Z', 'late', 'lt', 'zt']);
  assert.equal(F.lead, undefined);
  assert.equal(F.medOf, undefined);
});

// A browser reads the seeded estate through the served page.
const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;

async function openStats(options) {
  const opened = await openPage({ path: '/#/stats', ...options });
  await waitFor(() => opened.eval(`!!${q('#wall')}`), 'the stats page');
  return opened;
}

const wallIds = (page) => page.eval(`${qa('#wall .hb.wall .mono')}.map((e) => e.textContent)`);
const level = (page, k) => page.click(`#wall [data-st="level"][data-k="${k}"]`);

test('the seeded estate draws one Wall time chart with Task checked and every step row of the window', async () => {
  const page = await openStats({ variant: 'full' });
  try {
    assert.equal(await page.eval(`${qa('.chart h3')}.filter((h) => h.firstChild.textContent === 'Wall time').length`), 1);
    assert.deepEqual(await page.eval(`${qa('#wall [data-st="level"]')}.map((b) => [b.textContent, b.getAttribute('aria-checked')])`), [['Spec', 'false'], ['Plan', 'false'], ['Task', 'true']]);
    const ids = await wallIds(page);
    for (const row of ['S2-Q-REVIEW', 'S2-Q-FIX', 'S2-REVIEW']) assert.ok(ids.includes(row), row);
    const all = await page.eval(`(() => { const [from, to] = stRange(); return JSON.parse(JSON.stringify(figures({ from, to }, {}, store.estate).wall)); })()`);
    const ordered = all.filter((e) => e.kind === 'task' || e.kind === 'step');
    assert.deepEqual(ids, ordered.map((e) => e.id));
    assert.deepEqual(ids.map((id) => all.find((e) => e.id === id).v), ordered.map((e) => e.v).sort((x, y) => y - x));
    const icons = await page.eval(`${qa('#wall .hb.wall')}.map((r) => [r.querySelector('.mono').textContent, r.querySelector('.ic').className, r.querySelector('.ic svg').innerHTML])`);
    const svg = (name) => page.eval(`(() => { const t = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); t.innerHTML = window.ICONS[${JSON.stringify(name)}]; return t.innerHTML; })()`);
    const review = icons.find(([id]) => id === 'S2-Q-REVIEW');
    assert.ok(review[1].includes('st-review') || /st-(running|failed|abandoned)/.test(review[1]));
    if (review[1].includes('st-review')) assert.equal(review[2], await svg('eye'));
    const task = icons.find(([id]) => id === 'S2-Q-t');
    if (/sec/.test(task[1])) assert.equal(task[2], await svg('box'));
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('Plan level lists the plans and the specs without plans, Spec level the specs', async () => {
  const page = await openStats({ variant: 'full' });
  try {
    const nodes = await page.eval(`(() => { const [from, to] = stRange(); const E = store.estate; return JSON.parse(JSON.stringify(figures({ from, to }, {}, E).wall.map((e) => [e.id, e.kind, e.kind === 'spec' && E.nodes[e.id].children.every((c) => E.nodes[c].kind !== 'plan')]))); })()`);
    await level(page, 'plan');
    assert.deepEqual((await wallIds(page)).sort(), nodes.filter(([, k, planless]) => k === 'plan' || planless).map(([id]) => id).sort());
    await level(page, 'spec');
    assert.deepEqual((await wallIds(page)).sort(), nodes.filter(([, k]) => k === 'spec').map(([id]) => id).sort());
    assert.equal(await page.eval(`${qa('#wall .hb.wall .ic')}.length`), (await wallIds(page)).length);
  } finally {
    await page.close();
  }
});

test('a chevron opens a spec to its plans and step rows, a plan to its tasks and step rows, by click and by Enter, and the open rows outlive a level change', async () => {
  const page = await openStats({ variant: 'full' });
  try {
    await level(page, 'spec');
    const chev = (id) => `#wall [data-st="toggle"][data-id="${id}"]`;
    assert.equal(await page.eval(`${q(chev('S2'))}.getAttribute('aria-expanded')`), 'false');
    await page.click(chev('S2'));
    assert.equal(await page.eval(`${q(chev('S2'))}.getAttribute('aria-expanded')`), 'true');
    const under = async (id) => {
      const rows = await page.eval(`${qa('#wall .hb.wall')}.map((r) => [r.querySelector('.mono').textContent, parseInt(r.style.paddingLeft)])`);
      const i = rows.findIndex(([x]) => x === id);
      return rows.slice(i + 1).filter(([, pad]) => pad > rows[i][1]).map(([x]) => x);
    };
    const kids = await under('S2');
    for (const id of ['S2-P', 'S2-Q', 'S2-REVIEW']) assert.ok(kids.includes(id), id);
    await page.click(chev('S2-Q'));
    const deep = await under('S2-Q');
    for (const id of ['S2-Q-t', 'S2-Q-REVIEW', 'S2-Q-FIX']) assert.ok(deep.includes(id), id);
    await level(page, 'task');
    await level(page, 'spec');
    assert.equal(await page.eval(`${q(chev('S2'))}.getAttribute('aria-expanded')`), 'true');
    assert.equal(await page.eval(`${q(chev('S2-Q'))}.getAttribute('aria-expanded')`), 'true');
    await page.eval(`${q(chev('S2-Q'))}.focus()`);
    await page.key('Enter');
    assert.equal(await page.eval(`${q(chev('S2-Q'))}.getAttribute('aria-expanded')`), 'false');
    await page.click(chev('S2'));
    assert.equal(await page.eval(`${q(chev('S2'))}.getAttribute('aria-expanded')`), 'false');
  } finally {
    await page.close();
  }
});

test('a row id opens its node and a step row opens its container', async () => {
  const page = await openStats({ variant: 'full' });
  try {
    const target = (id) => page.eval(`${qa('#wall .mono')}.find((e) => e.textContent === ${JSON.stringify(id)}).dataset.id`);
    assert.equal(await target('S2-Q-REVIEW'), 'S2-Q');
    assert.equal(await target('S2-Q-t'), 'S2-Q-t');
    await page.eval(`${qa('#wall .mono')}.find((e) => e.textContent === 'S2-Q-REVIEW').click()`);
    await waitFor(() => page.eval(`location.hash.includes('S2-Q')`), 'the container opened');
    assert.equal(await page.eval(`route.item`), 'S2-Q');
  } finally {
    await page.close();
  }
});

// The seed's runs last seconds, which every level's median reads as the same 0s; stretching each one back from its end tells the levels apart.
function stretched() {
  const data = structuredClone(seeded('full'));
  data.estate.runs.forEach((r) => {
    if (r.end) r.start = new Date(Date.parse(r.end) - (Date.parse(r.end) - Date.parse(r.start)) * 600).toISOString();
  });
  return data;
}

test('the Wall time tile is the median of the selected level\'s top entries and has no control of its own', async () => {
  const page = await openStats({ data: stretched() });
  try {
    const W = await page.eval(`(() => { const [from, to] = stRange(); const E = store.estate; return JSON.parse(JSON.stringify(figures({ from, to }, {}, E).wall.map((e) => ({ ...e, planless: e.kind === 'spec' && E.nodes[e.id].children.every((c) => E.nodes[c].kind !== 'plan') })))); })()`);
    const top = { spec: (e) => e.kind === 'spec', plan: (e) => e.kind === 'plan' || e.planless, task: (e) => e.kind === 'task' || e.kind === 'step' };
    const med = (k) => {
      const v = W.filter(top[k]).map((e) => e.v).sort((x, y) => x - y);
      return page.eval(`pnDur(${v[Math.floor((v.length - 1) / 2)]})`);
    };
    const tile = () => page.eval(`${qa('.tile')}.find((t) => t.querySelector('.tl').textContent.trim() === 'Wall time').querySelector('.tv').textContent`);
    assert.equal(await page.eval(`${qa('.tile')}.some((t) => t.querySelector('.seg'))`), false);
    const seen = new Set();
    for (const k of ['spec', 'plan', 'task']) {
      const want = await med(k);
      await level(page, k);
      assert.equal(await tile(), want, k);
      seen.add(want);
    }
    assert.ok(seen.size > 1, 'the levels differ');
  } finally {
    await page.close();
  }
});

test('By spec heads its time column Wall time and shows each spec\'s own entry or a dash', async () => {
  const page = await openStats({ variant: 'full' });
  try {
    const m = await page.eval(`(() => {
      const [from, to] = stRange(); const W = figures({ from, to }, {}, store.estate).wall;
      const t = ${qa('.chart')}.find((c) => c.querySelector('h3').textContent === 'By spec');
      return JSON.parse(JSON.stringify({ head: [...t.querySelectorAll('th')].map((h) => h.textContent), rows: [...t.querySelectorAll('tr.click')].map((r) => [r.dataset.id, r.children[4].textContent, (W.find((e) => e.id === r.dataset.id) || {}).v ?? null]) }));
    })()`);
    assert.equal(m.head[4], 'Wall time');
    assert.ok(m.rows.some(([, , v]) => v !== null));
    for (const [, shown, v] of m.rows) assert.equal(shown, v === null ? '—' : await page.eval(`pnDur(${v})`));
  } finally {
    await page.close();
  }
});

test('an export draws Wall time with the plan review step row at Task level', async () => {
  const page = await openStats({ html: exportedFull() });
  try {
    assert.ok((await wallIds(page)).includes('S2-Q-REVIEW'));
  } finally {
    await page.close();
  }
});
