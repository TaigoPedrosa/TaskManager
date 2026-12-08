import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { openPage } from './browser.mjs';
import { loadPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const JS = new URL('../../src/taskmanager/web/static/js/', import.meta.url);
const ctx = vm.createContext({ store: { now: () => Date.parse('2026-03-10T10:00:00.000Z') } });
vm.runInContext(fs.readFileSync(new URL('model.js', JS), 'utf8'), ctx);
const stateOf = (n, E) => vm.runInContext(`nodeState(${JSON.stringify(n)}, ${JSON.stringify(E)})`, ctx);

const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;
const ids = (page, col) => page.eval(`${qa(`.col[data-col="${col}"] .card`)}.map((c) => c.dataset.id)`);

async function withPage(fn) {
  const page = await openPage({ variant: 'full' });
  try {
    const out = await fn(page);
    assert.deepEqual(page.errors, []);
    return out;
  } finally {
    await page.close();
  }
}

const task = (id, parent, status = 'COMPLETED') => ({ id, kind: 'task', status, parent, children: [], deps: [], sched: [], findings_open: 0, verify_failing: 0 });
const plan = (extra = {}) => ({ id: 'P', kind: 'plan', status: 'READY', parent: null, children: ['P-t'], deps: [], sched: [], findings_open: 0, verify_failing: 0, ...extra });
const live = (step, outcome = 'running') => ({ node: 'P', step, round: 1, start: '2026-03-10T09:00:00.000Z', end: null, outcome });
const world = (p, runs = [], t = task('P-t', 'P')) => ({ nodes: { P: p, 'P-t': t }, runs, decisions: [], meta: { wave: 1 } });
const own = (p, runs) => stateOf(p, world(p, runs));

test('the full seed holds a plan whose landing runs and a spec landed and under its own review', () => {
  const { estate } = seeded('full');
  const live = (id) => estate.runs.filter((r) => r.node === id && r.end === null).map((r) => r.step);
  assert.equal(estate.nodes['S1-P3'].status, 'MERGING');
  assert.deepEqual(live('S1-P3'), ['merge']);
  assert.equal(estate.nodes['S2'].status, 'REVIEWING');
  assert.deepEqual(live('S2'), ['review']);
  assert.ok(estate.runs.some((r) => r.node === 'S2' && r.step === 'merge' && r.outcome === 'landed'));
  assert.deepEqual(estate.nodes['S1-P3'].children, ['S1-P3-t']);
});

test('a plan or spec with a live run of its own reads that step, and the seed keeps every other state', () => {
  const { estate } = seeded('full');
  const got = Object.fromEntries(Object.values(estate.nodes).map((n) => [n.id, stateOf(n, estate)]));
  assert.equal(got['S1-P3'], 'merge');
  assert.equal(got.S2, 'review');
  assert.deepEqual(
    ['S2-P', 'S2-P-t', 'S1-P3-t', 'S1-P2', 'S1-P1-held', 'S1-P1-merging', 'S1-P1-queued', 'S1-P1-reviewing'].map((id) => got[id]),
    ['landed', 'landed', 'landed', 'blocked', 'held', 'merge', 'wait-merge', 'review'],
  );
});

for (const step of ['review', 'fix', 'merge']) {
  test(`a plan running its own ${step} reads ${step} though every task landed`, () => {
    assert.equal(own(plan(), [live(step)]), step);
  });
}

test('a plan whose own run is held reads held', () => {
  assert.equal(own(plan(), [live('merge', 'held')]), 'held');
});

test('a plan with its own next step planned reads queued-<step>, or wait-merge for a landing', () => {
  assert.equal(own(plan({ sched: [[2, 'review', 'planned']] })), 'queued-review');
  assert.equal(own(plan({ sched: [[2, 'fix', 'planned']] })), 'queued-fix');
  assert.equal(own(plan({ sched: [[2, 'merge', 'planned']] })), 'wait-merge');
});

test('a plan with its own step planned rolls up from its tasks while one has not landed', () => {
  const p = plan({ sched: [[2, 'merge', 'planned']] });
  assert.equal(stateOf(p, world(p, [], task('P-t', 'P', 'READY'))), 'ready');
});

test('a plan with nothing of its own planned or running rolls up from its tasks', () => {
  assert.equal(own(plan(), []), 'landed');
});

test('a failed plan reads failed', () => {
  assert.equal(own(plan({ status: 'FAILED' }), []), 'failed');
});

test('the Now board puts S1-P3 in Merge and S2 in Review, each card naming its kind', async () => {
  await withPage(async (page) => {
    assert.ok((await ids(page, 'merge')).includes('S1-P3'));
    assert.ok((await ids(page, 'review')).includes('S2'));
    assert.equal(await page.eval(`document.querySelector('.card[data-id="S1-P3"] .kind').textContent`), 'plan');
    assert.equal(await page.eval(`document.querySelector('.card[data-id="S2"] .kind').textContent`), 'spec');
    assert.equal(await page.eval(`document.querySelector('.card[data-id="S1-P1-merging"] .kind')`), null);
  });
});

test('the Now board lists a plan in Landed for its own landing within 24 hours, and in no other column for its tasks', async () => {
  await withPage(async (page) => {
    assert.ok((await ids(page, 'landed')).includes('S2-P'));
    for (const col of ['implement', 'review', 'fix', 'merge'])
      for (const id of await ids(page, col)) assert.ok(!['S1', 'S1-P1', 'S1-P2'].includes(id), `${id} in ${col}`);
  });
});

test('the Now board puts a plan with a held run or a failed status in Waiting on you', async () => {
  await withPage(async (page) => {
    await page.eval(`store.estate.runs.find((r) => r.node === 'S1-P3' && r.end === null).outcome = 'held'; store.estate.nodes['S2'].status = 'FAILED'; go()`);
    const waiting = await ids(page, 'waiting');
    assert.ok(waiting.includes('S1-P3') && waiting.includes('S2'));
    assert.ok(!(await ids(page, 'merge')).includes('S1-P3'));
    assert.ok(!(await ids(page, 'review')).includes('S2'));
  });
});

test('Ahead lists a plan or spec whose own next step is planned and none that is running', async () => {
  await withPage(async (page) => {
    const chips = await page.eval(`${qa('#ahead .chip[data-id]')}.map((c) => c.dataset.id)`);
    for (const id of ['S1', 'S1-P1', 'S1-P2']) assert.ok(chips.includes(id), id);
    assert.ok(!chips.includes('S1-P3') && !chips.includes('S2'));
  });
});

test('with notify on, a plan or spec moving into FAILED raises one notification, as a task does', async () => {
  const notes = [];
  let socket;
  const page = loadPage({
    url: '/now',
    fetch: async () => undefined,
    beforeScripts(w) {
      w.Notification = class {
        static permission = 'granted';
        constructor(title, { body }) {
          notes.push([title, body]);
        }
      };
      const Socket = w.WebSocket;
      w.WebSocket = class extends Socket {
        constructor(url) {
          super(url);
          socket = this;
        }
      };
      w.setTimeout = () => 0;
    },
  });
  page.run('renderNow = () => {};');
  const n = (id, kind, status) => ({ id, kind, title: id, status, parent: null, target: 'S1', sched: [], deps: [], children: [] });
  socket.open();
  socket.message({ type: 'snapshot', re: null, hash: 'h', estate: { meta: { now: '2026-01-01T00:00:00+00:00' }, nodes: { S1: n('S1', 'spec', 'READY'), 'S1-P': n('S1-P', 'plan', 'READY') }, runs: [], decisions: [] }, windows: {}, bodies: {} });
  await page.run('store.setNotify(true)');
  const fail = (node) => ({ type: 'update', re: null, hash: 'h2', items: [{ op: 'node', node }] });
  socket.message(fail(n('S1-P', 'plan', 'FAILED')));
  socket.message(fail(n('S1-P', 'plan', 'FAILED')));
  socket.message(fail(n('S1', 'spec', 'FAILED')));
  assert.deepEqual(notes, [['S1-P failed', 'S1-P'], ['S1 failed', 'S1']]);
});
