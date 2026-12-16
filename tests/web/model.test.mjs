import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { seeded } from './seeded.mjs';

// The model reads the page's clock through `store.now()`; here it is the clock of the estate last built.
let current = null;
let skew = 0;
const ctx = vm.createContext({ store: { now: () => Date.parse(current.meta.now) + skew } });
vm.runInContext(fs.readFileSync(new URL('../../src/taskmanager/web/static/js/model.js', import.meta.url), 'utf8'), ctx);
const m = (name) => vm.runInContext(name, ctx);
const VmSet = vm.runInContext('Set', ctx);
const j = (x) => JSON.parse(JSON.stringify(x, (_, v) => (v instanceof VmSet ? [...v] : v)));

const T0 = Date.parse('2026-03-10T00:00:00.000Z');
const MIN = 60000;
const at = (min) => new Date(T0 + min * MIN).toISOString();

function task(id, parent, status, sched, extra = {}) {
  return { id, kind: 'task', status, parent, children: [], deps: [], review: false, fix: false, merge: null, sched, findings_open: 0, verify_failing: 0, ...extra };
}
function container(id, kind, parent, children, extra = {}) {
  return { id, kind, status: 'READY', parent, children, deps: [], review: false, fix: false, merge: null, sched: [], findings_open: 0, verify_failing: 0, ...extra };
}
function run(node, step, round, s, e, outcome, extra = {}) {
  return { node, step, round, start: at(s), end: e === null ? null : at(e), outcome, harness: 'claude', model: 'sonnet', tier: 'standard', wave: 1, ...extra };
}
function decision(id, state, holds, raised, answered, spec = 'S') {
  return { id, state, holds, raised: at(raised), at: answered === null ? null : at(answered), spec };
}
function estate(nodes, runs, decisions, meta = {}) {
  return (current = {
    meta: { now: at(600), wave: 7, specs: ['S'], ...meta },
    nodes: Object.fromEntries(nodes.map((n) => [n.id, n])),
    runs,
    decisions,
    merges: [],
  });
}

// A spec of one plan of four tasks, each wave, run and decision carrying its own number.
function work() {
  return estate(
    [
      container('S', 'spec', null, ['P'], { merge: 6, sched: [[6, 'merge', 'planned']] }),
      container('P', 'plan', 'S', ['a', 'b', 'c', 'd'], { merge: 5, sched: [[5, 'merge', 'planned']] }),
      task('a', 'P', 'DONE', [[1, 'implement', 'done'], [2, 'review', 'done'], [3, 'merge', 'done']], { review: true }),
      task('b', 'P', 'IMPLEMENTING', [[2, 'implement', 'running'], [3, 'merge', 'planned']], { findings_open: 2, verify_failing: 1 }),
      task('c', 'P', 'READY', [[4, 'implement', 'planned'], [5, 'merge', 'planned']], { deps: ['b'], verify_failing: 1 }),
      task('d', 'P', 'REVIEWING', [[2, 'implement', 'done'], [3, 'review', 'running'], [4, 'merge', 'planned']], { review: true, findings_open: 1, verify_failing: 1 }),
    ],
    [
      run('a', 'implement', 1, 10, 40, 'complete', { model: 'sonnet' }),
      run('a', 'review', 1, 50, 70, 'approve', { model: 'sonnet' }),
      run('a', 'merge', 1, 80, 90, 'merged', { model: 'sonnet' }),
      run('b', 'implement', 1, 100, null, 'running', { harness: 'codex', model: 'gpt-x', tier: 'strong' }),
      run('d', 'implement', 1, 15, 45, 'complete', { model: 'haiku', tier: 'light' }),
      run('d', 'review', 1, 200, null, 'running', { model: 'haiku', tier: 'light' }),
    ],
    [
      decision('q1', 'open', ['c'], 300, null),
      decision('q2', 'answered', [], 100, 160),
      decision('q3', 'answered', [], -100, -50),
    ],
  );
}

// Plans that each hold one combination of task states.
function states() {
  const done = (id, parent) => task(id, parent, 'DONE', [[1, 'implement', 'done']]);
  const plan = (id, children, extra) => container(id, 'plan', 'ZS', children, extra);
  return estate(
    [
      container('ZS', 'spec', null, ['PE', 'PD', 'PF', 'PW', 'PH', 'PQ', 'PM', 'PY', 'PB', 'PL', 'PA', 'PS', 'PX']),
      plan('PE', []),
      plan('PD', [], { status: 'DONE' }),
      plan('PF', ['l1', 'zf', 'zw']),
      plan('PW', ['l2', 'zw2', 'zh']),
      plan('PH', ['l3', 'zh2']),
      plan('PQ', ['l4', 'zq']),
      plan('PM', ['l5', 'zm']),
      plan('PY', ['l6', 'zr']),
      plan('PB', ['l7', 'zb']),
      plan('PL', ['l8']),
      plan('PA', ['t_nr', 't_r', 't_done', 't_ok']),
      plan('PS', ['ze', 'zg', 'zg2']),
      plan('PX', ['x1', 'x2'], { sched: [[3, 'merge', 'planned']] }),
      done('l1', 'PF'),
      done('l2', 'PW'),
      done('l3', 'PH'),
      done('l4', 'PQ'),
      done('l5', 'PM'),
      done('l6', 'PY'),
      done('l7', 'PB'),
      task('l8', 'PL', 'DONE', [[1, 'implement', 'done']]),
      task('zf', 'PF', 'FAILED', [[1, 'implement', 'done']]),
      task('zw', 'PF', 'READY', [[2, 'implement', 'planned']]),
      task('zw2', 'PW', 'READY', [[2, 'implement', 'planned']], { findings_open: 4 }),
      task('zh', 'PW', 'IMPLEMENTING', [[3, 'implement', 'running']], { findings_open: 3 }),
      task('zh2', 'PH', 'IMPLEMENTING', [[3, 'implement', 'running']]),
      task('zq', 'PQ', 'IMPLEMENTED', [[1, 'implement', 'done'], [2, 'review', 'planned']]),
      task('zm', 'PM', 'IMPLEMENTED', [[1, 'implement', 'done'], [2, 'merge', 'planned']]),
      task('zr', 'PY', 'READY', [[2, 'implement', 'planned']]),
      task('zb', 'PB', 'READY', [[2, 'implement', 'planned']], { deps: ['zq'] }),
      task('t_nr', 'PA', 'READY', [[1, 'implement', 'planned']], { verify_failing: 1 }),
      task('t_r', 'PA', 'IMPLEMENTED', [[1, 'implement', 'done']], { verify_failing: 1 }),
      task('t_done', 'PA', 'DONE', [[1, 'implement', 'done']], { verify_failing: 1 }),
      task('t_ok', 'PA', 'IMPLEMENTED', [[1, 'implement', 'done']], { verify_failing: 0 }),
      task('ze', 'PS', 'FIXING', [[1, 'implement', 'done'], [2, 'review', 'done'], [3, 'fix', 'planned'], [4, 'merge', 'planned']], { review: true, fix: true, findings_open: 5 }),
      task('zg', 'PS', 'FAILED', [[1, 'implement', 'done'], [2, 'merge', 'done']]),
      task('zg2', 'PS', 'FAILED', [[1, 'implement', 'done'], [2, 'merge', 'done']]),
      task('x1', 'PX', 'READY', [[2, 'implement', 'planned']]),
      task('x2', 'PX', 'READY', []),
    ],
    [
      run('zh', 'implement', 1, 10, null, 'held'),
      run('zh2', 'implement', 1, 11, null, 'held'),
      run('t_r', 'implement', 1, 12, 20, 'complete'),
      run('t_done', 'implement', 1, 13, 21, 'complete'),
      run('t_ok', 'implement', 1, 14, 22, 'complete'),
      run('ze', 'implement', 1, 1, 5, 'release'),
      run('ze', 'implement', 2, 6, 9, 'complete'),
      run('ze', 'review', 1, 10, 15, 'reject'),
      run('zg', 'merge', 1, 30, 31, 'own_defect'),
      run('zg2', 'merge', 1, 32, 33, 'release'),
    ],
    [
      decision('dec-w', 'open', ['zw', 'zw2'], 1, null, 'ZS'),
    ],
  );
}

test('rel drops the parent id prefix and only a whole segment of it', () => {
  assert.equal(m('rel')('S1-P1-task-a', 'S1-P1'), 'task-a');
  assert.equal(m('rel')('S1-P1x-a', 'S1-P1'), 'S1-P1x-a');
  assert.equal(m('rel')('S1-P1', 'S1-P1'), 'S1-P1');
  assert.equal(m('rel')('S1-P1-a', null), 'S1-P1-a');
  assert.equal(m('rel')('other-a', 'S1'), 'other-a');
  assert.equal(m('rel')('null-a', null), 'null-a');
  assert.equal(m('rel')('undefined-a', undefined), 'undefined-a');
});

test('taskState reads each state from the task, its runs, its decisions and its dependencies', () => {
  const W = work();
  const S = states();
  const ts = (E, id) => m('taskState')(E.nodes[id], E);
  assert.equal(ts(W, 'a'), 'done');
  assert.equal(ts(S, 'l8'), 'done');
  assert.equal(ts(S, 'zf'), 'failed');
  assert.equal(ts(W, 'c'), 'waiting');
  assert.equal(ts(S, 'zw2'), 'waiting');
  assert.equal(ts(W, 'b'), 'implement');
  assert.equal(ts(W, 'd'), 'review');
  assert.equal(ts(S, 'zh'), 'held');
  assert.equal(ts(S, 'zq'), 'queued-review');
  assert.equal(ts(S, 'zm'), 'wait-merge');
  assert.equal(ts(S, 'zr'), 'ready');
  assert.equal(ts(S, 'zb'), 'blocked');
  assert.equal(ts(S, 'x1'), 'ready');
});

test('a finished run and a planned fix leave the task queued, not running', () => {
  const E = states();
  assert.equal(m('taskState')(E.nodes.t_r, E), 'ready');
  assert.equal(m('taskState')(E.nodes.ze, E), 'queued-fix');
});

test('a BLOCKED_BY state reads blocked after landed, failed, waiting and a live run, and before a queued step', () => {
  const sched = [[3, 'review', 'planned']];
  const E = estate(
    [
      container('S', 'spec', null, ['a', 'b', 'c', 'd', 'e', 'f']),
      task('a', 'S', 'READY', [], { state: 'BLOCKED_BY_TASK' }),
      task('b', 'S', 'IMPLEMENTING', sched, { state: 'BLOCKED_BY_FILE' }),
      task('c', 'S', 'DONE', [], { state: 'BLOCKED_BY_TASK' }),
      task('d', 'S', 'FAILED', [], { state: 'BLOCKED_BY_TASK' }),
      task('e', 'S', 'READY', [], { state: 'BLOCKED_BY_TASK' }),
      task('f', 'S', 'IMPLEMENTING', [], { state: 'BLOCKED_BY_TASK' }),
    ],
    [run('f', 'implement', 1, 5, null, null)],
    [decision('d1', 'open', ['e'], 1, null)],
  );
  const ts = (id) => m('taskState')(E.nodes[id], E);
  assert.deepEqual(['a', 'b', 'c', 'd', 'e', 'f'].map(ts), ['blocked', 'blocked', 'done', 'failed', 'waiting', 'implement']);
});

test('nodeState folds the tasks under a container, failed before waiting before held', () => {
  const E = states();
  const ns = (id) => m('nodeState')(E.nodes[id], E);
  assert.equal(ns('PE'), 'ready');
  assert.equal(ns('PD'), 'done');
  assert.equal(ns('PF'), 'failed');
  assert.equal(ns('PW'), 'waiting');
  assert.equal(ns('PH'), 'held');
  assert.equal(ns('PQ'), 'implement');
  assert.equal(ns('PM'), 'implement');
  assert.equal(ns('PY'), 'ready');
  assert.equal(ns('PB'), 'blocked');
  assert.equal(ns('PL'), 'done');
  assert.equal(ns('l8'), 'done');
  assert.equal(ns('zf'), 'failed');
});

test('attention counts a decision once however many tasks it holds, and a failed check only with a run', () => {
  const E = states();
  const at2 = (id) => j(m('attention')(E.nodes[id], E));
  assert.deepEqual(at2('PW'), { waiting: 1, held: 1, findings: 7, failed: 0 });
  assert.deepEqual(at2('PA'), { waiting: 0, held: 0, findings: 0, failed: 1 });
  assert.equal(at2('t_nr').failed, 0);
  assert.equal(at2('t_r').failed, 1);
  assert.equal(at2('t_done').failed, 0);
  assert.equal(at2('t_ok').failed, 0);
  assert.equal(at2('ZS').waiting, 1);
  assert.equal(at2('PF').waiting, 1);
  assert.equal(at2('PY').waiting, 0);
});

test('span, progress and tasksOf follow the tree and the container land wave', () => {
  const W = work();
  const S = states();
  assert.deepEqual(j(m('span')(S.nodes.PL, S)), [1, 1]);
  assert.deepEqual(j(m('span')(W.nodes.a, W)), [1, 3]);
  assert.deepEqual(j(m('span')(W.nodes.c, W)), [4, 5]);
  assert.deepEqual(j(m('span')(W.nodes.P, W)), [1, 5]);
  assert.deepEqual(j(m('span')(W.nodes.S, W)), [1, 6]);
  assert.deepEqual(j(m('span')(S.nodes.PF, S)), [1, 2]);
  assert.deepEqual(j(m('span')(S.nodes.PE, S)), [7, 7]);
  assert.deepEqual(j(m('span')(S.nodes.x2, S)), [7, 7]);
  assert.deepEqual(j(m('progress')(W.nodes.S, W)), [1, 4]);
  assert.deepEqual(j(m('progress')(S.nodes.PE, S)), [0, 0]);
  assert.deepEqual(j(m('tasksOf')('P', W).map((t) => t.id)), ['a', 'b', 'c', 'd']);
  assert.equal(m('specOf')('d', W), 'S');
  assert.equal(m('specOf')('S', W), 'S');
});

test('stripCells holds only the steps the task has, each with its own waves', () => {
  const W = work();
  const S = states();
  const cells = (E, id) => j(m('stripCells')(E.nodes[id], E)).map((c) => [c.k, c.s]);
  assert.deepEqual(cells(W, 'a'), [['implement', 'done'], ['review', 'done'], ['merge', 'done'], ['merge-target', 'pending']]);
  assert.deepEqual(cells(W, 'b'), [['implement', 'implement'], ['merge', 'pending'], ['merge-target', 'pending']]);
  assert.deepEqual(cells(W, 'c'), [['implement', 'blocked'], ['merge', 'blocked'], ['merge-target', 'pending']]);
  assert.deepEqual(cells(W, 'd'), [['implement', 'done'], ['review', 'review'], ['merge', 'pending'], ['merge-target', 'pending']]);
  assert.deepEqual(cells(S, 'ze'), [['implement', 'done'], ['review', 'findings'], ['fix', 'pending'], ['merge', 'pending'], ['merge-target', 'pending']]);
  assert.deepEqual(cells(S, 'zh'), [['implement', 'held'], ['merge-target', 'pending']]);
  assert.deepEqual(cells(S, 'zg'), [['implement', 'done'], ['merge', 'failed'], ['merge-target', 'pending']]);
  assert.deepEqual(cells(S, 'zg2'), [['implement', 'done'], ['merge', 'done'], ['merge-target', 'pending']]);
  assert.deepEqual(cells(S, 'zb'), [['implement', 'blocked'], ['merge-target', 'pending']]);
  assert.deepEqual(cells(S, 'zm'), [['implement', 'done'], ['merge', 'pending'], ['merge-target', 'pending']]);
});

test('each cell carries its waves, run, rounds, findings and merge target apart from the run chip', () => {
  const W = work();
  const S = states();
  const [a1, a2, a3, land] = j(m('stripCells')(W.nodes.a, W));
  assert.deepEqual([a1.waves, a2.waves, a3.waves, land.waves], [[1], [2], [3], [6]]);
  assert.equal(a1.run.model, 'sonnet');
  assert.equal(a3.into, 'S');
  assert.equal(a1.into, null);
  assert.equal(land.run, null);
  const [, d2] = j(m('stripCells')(W.nodes.d, W));
  assert.equal(d2.findings, 1);
  assert.equal(d2.cur, true);
  const [e1, e2, e3] = j(m('stripCells')(S.nodes.ze, S));
  assert.equal(e1.rounds, 2);
  assert.equal(e1.findings, 0);
  assert.equal(e2.findings, 5);
  assert.equal(e2.cur, false);
  assert.equal(e3.run, null);
  assert.equal(e3.rounds, 0);
});

test('a merged spec marks the land cell landed and a running merge of it marks it merge', () => {
  const F = work();
  F.runs.push(run('S', 'merge', 1, 500, null, 'running'));
  assert.equal(j(m('stripCells')(F.nodes.a, F)).pop().s, 'merge');
  const G = work();
  G.nodes.S.status = 'DONE';
  G.runs.push(run('S', 'merge', 1, 500, 510, 'merged'));
  assert.equal(j(m('stripCells')(G.nodes.a, G)).pop().s, 'done');
  const H = work();
  H.nodes.S.status = 'DONE';
  H.runs.push(run('S', 'merge', 1, 500, 510, 'release'));
  assert.equal(j(m('stripCells')(H.nodes.a, H)).pop().s, 'pending');
  const I = work();
  I.nodes.S.status = 'DONE';
  I.runs.push(run('S', 'merge', 1, 500, 510, 'release'), run('S', 'merge', 2, 520, 530, 'merged'));
  assert.equal(j(m('stripCells')(I.nodes.a, I)).pop().s, 'done');
  const K = work();
  K.nodes.S.status = 'DONE';
  K.runs.push(run('S', 'merge', 1, 500, 510, 'merged'), run('S', 'merge', 2, 520, 530, 'release'));
  assert.equal(j(m('stripCells')(K.nodes.a, K)).pop().s, 'pending');
  const L = work();
  L.runs.push(run('S', 'merge', 1, 500, 510, 'merged'));
  assert.equal(j(m('stripCells')(L.nodes.a, L)).pop().s, 'pending');
});

test('a task with no parent is its own spec and has no land cell', () => {
  const E = estate([task('solo', null, 'READY', [[1, 'implement', 'planned']])], [], [], { specs: [] });
  assert.deepEqual(j(m('stripCells')(E.nodes.solo, E)).map((c) => [c.k, c.s]), [['implement', 'pending']]);
});

test('a decision held by an ancestor holds every task under it', () => {
  const E = work();
  E.decisions.push(decision('qp', 'open', ['P'], 10, null));
  assert.equal(m('taskState')(E.nodes.b, E), 'waiting');
  assert.deepEqual(j(m('attention')(E.nodes.P, E)).waiting, 2);
  E.decisions.push(decision('qa', 'answered', ['b'], 5, 6));
  E.decisions.find((d) => d.id === 'qp').state = 'answered';
  assert.equal(m('taskState')(E.nodes.b, E), 'implement');
});

test('nodeState reads a task with its own state and a container as running while any step runs', () => {
  const W = work();
  assert.equal(m('nodeState')(W.nodes.d, W), 'review');
  const E = states();
  E.nodes.PE.status = 'DONE';
  assert.equal(m('nodeState')(E.nodes.PE, E), 'done');
  for (const step of ['implement', 'review', 'fix', 'merge']) {
    const R = estate(
      [container('S', 'spec', null, ['P']), container('P', 'plan', 'S', ['t']), task('t', 'P', 'IMPLEMENTING', [[1, step, 'running']])],
      [run('t', step, 1, 10, null, 'running')],
      [],
    );
    assert.equal(m('taskState')(R.nodes.t, R), step);
    assert.equal(m('nodeState')(R.nodes.P, R), 'implement', step);
  }
});

const ALL = { from: T0, to: T0 + 600 * MIN };

test('figures sums, merges and splits the runs in the window', () => {
  const E = work();
  const F = m('figures')(ALL, {}, E);
  assert.equal(F.agent, 990 * MIN);
  assert.equal(F.busy, 565 * MIN);
  assert.equal(F.idle, 35 * MIN);
  assert.equal(F.par, 990 / 565);
  assert.deepEqual(j(F.byStep), { implement: [560 * MIN, 3], review: [420 * MIN, 2], merge: [10 * MIN, 1] });
  assert.deepEqual(j(F.byTier), { standard: [60 * MIN, 3], light: [430 * MIN, 2], strong: [500 * MIN, 1] });
  assert.deepEqual(j(F.byHarn), {
    claude: { t: 490 * MIN, n: 5, models: ['sonnet', 'haiku'], tiers: ['standard', 'light'] },
    codex: { t: 500 * MIN, n: 1, models: ['gpt-x'], tiers: ['strong'] },
  });
  assert.deepEqual(j(F.fp), [1, 1]);
  assert.equal(F.lands.length, 1);
  assert.deepEqual(j(F.lead), [{ id: 'a', kind: 'task', v: 80 * MIN, segs: [['implement', 30 * MIN], ['wait', 10 * MIN], ['review', 20 * MIN], ['wait', 10 * MIN], ['merge', 10 * MIN]] }]);
  assert.equal(F.medOf('task'), 80 * MIN);
  assert.deepEqual(j(F.landDay), { [F.days[0]]: 1 });
  assert.equal(Object.values(j(F.landDay)).reduce((a, b) => a + b, 0), 1);
  assert.deepEqual(j(F.waits.map((w) => [w.d.id, w.v])), [['q1', 300 * MIN], ['q2', 60 * MIN]]);
  assert.equal(F.open, 1);
  assert.equal(F.longest, 300 * MIN);
  assert.equal(F.end, T0 + 600 * MIN);
});

test('figures clips each run to the window and ends at now', () => {
  const E = work();
  const F = m('figures')({ from: T0 + 60 * MIN, to: T0 + 150 * MIN }, {}, E);
  assert.equal(F.agent, 70 * MIN);
  assert.equal(F.busy, 70 * MIN);
  assert.equal(F.end, T0 + 150 * MIN);
  assert.equal(F.lands.length, 1);
  assert.deepEqual(j(F.fp), [1, 1]);
  assert.deepEqual(j(F.waits.map((w) => w.d.id)), ['q1', 'q2']);
  const late = m('figures')({ from: T0 + 590 * MIN, to: T0 + 900 * MIN }, {}, E);
  assert.equal(late.end, T0 + 600 * MIN);
  assert.equal(late.agent, 20 * MIN);
  assert.equal(late.lands.length, 0);
  assert.deepEqual(j(late.fp), [0, 0]);
  assert.equal(late.medOf('task'), null);
});

test('figures filters by spec, harness and step and never reads a zoom', () => {
  const E = work();
  assert.equal(m('figures')(ALL, { h: ['codex'] }, E).agent, 500 * MIN);
  assert.equal(m('figures')(ALL, { k: ['review'] }, E).agent, 420 * MIN);
  assert.equal(m('figures')(ALL, { sp: ['S'] }, E).agent, 990 * MIN);
  const none = m('figures')(ALL, { sp: ['X'] }, E);
  assert.equal(none.agent, 0);
  assert.equal(none.par, 0);
  assert.equal(none.waits.length, 0);
  assert.equal(m('figures')(ALL, { h: ['codex'], k: ['review'] }, E).agent, 0);
  assert.deepEqual(j(m('figures')(ALL, {}, E)), j(m('figures')(ALL, {}, E)));
});

test('lanes lists each node with a run under its parent, in window and filter', () => {
  const E = work();
  const L = (win, f) => j(m('lanes')(win, f, E).lanes.map((l) => [l.id, l.depth, l.grp, l.runs.length]));
  assert.deepEqual(L(ALL, {}), [['S', 0, true, 0], ['P', 1, true, 0], ['a', 2, false, 3], ['b', 2, false, 1], ['d', 2, false, 2]]);
  assert.deepEqual(L(ALL, { k: ['review'] }), [['S', 0, true, 0], ['P', 1, true, 0], ['a', 2, false, 1], ['d', 2, false, 1]]);
  assert.deepEqual(L({ from: T0 + 500 * MIN, to: ALL.to }, {}), [['S', 0, true, 0], ['P', 1, true, 0], ['b', 2, false, 1], ['d', 2, false, 1]]);
  assert.deepEqual(L({ from: T0 + 500 * MIN, to: ALL.to }, { sp: ['X'] }), []);
  assert.equal(m('lanes')(ALL, {}, E).rs.length, 6);
  assert.deepEqual(L(ALL, { pl: ['P'] }), L(ALL, {}));
  assert.deepEqual(L(ALL, { pl: ['X'] }), []);
  assert.deepEqual(L(ALL, { pl: ['a'] }), [['S', 0, true, 0], ['P', 1, true, 0], ['a', 2, false, 3]]);
  assert.equal(m('figures')(ALL, { pl: ['X'] }, E).agent, 0);
  assert.equal(m('figures')(ALL, { pl: ['P'] }, E).agent, m('figures')(ALL, {}, E).agent);
});

test('hiddenCount counts the items ending below the viewport and is 0 at the bottom', () => {
  const h = [30, 40, 50, 60, 70];
  assert.equal(m('hiddenCount')(h, { scrollTop: 0, height: 100 }), 3);
  assert.equal(m('hiddenCount')(h, { scrollTop: 0, height: 120 }), 2);
  assert.equal(m('hiddenCount')(h, { scrollTop: 0, height: 119 }), 3);
  assert.equal(m('hiddenCount')(h, { scrollTop: 35, height: 100 }), 2);
  assert.equal(m('hiddenCount')(h, { scrollTop: 110, height: 100 }), 1);
  assert.equal(m('hiddenCount')(h, { scrollTop: 150, height: 100 }), 0);
  assert.equal(m('hiddenCount')(h, { scrollTop: 190, height: 100 }), 0);
  assert.equal(m('hiddenCount')([], { scrollTop: 0, height: 100 }), 0);
});

test('cutAt fits the chips before a +N chip whose own width counts', () => {
  const w = [40, 50, 60];
  const cut = (room, more, gap) => m('cutAt')(w, room, more, gap);
  assert.equal(cut(158, 30, 4), 3);
  assert.equal(cut(157, 30, 4), 2);
  assert.equal(cut(128, 30, 4), 2);
  assert.equal(cut(127, 30, 4), 1);
  assert.equal(cut(74, 30, 4), 1);
  assert.equal(cut(73, 30, 4), 0);
  assert.equal(cut(0, 30, 4), 0);
  assert.equal(cut(110, 12, 4), 2);
  assert.equal(cut(110, 13, 4), 1);
  assert.equal(cut(110, 12, 5), 1);
  assert.equal(m('cutAt')([], 10), 0);
  assert.equal(m('cutAt')([20], 20), 1);
  assert.equal(m('cutAt')([20, 20], 44), 2);
  assert.equal(m('cutAt')([20, 20, 20], 52), 1);
  assert.equal(m('cutAt')([20, 20, 20], 51), 0);
});

test('panelShift scrolls the board until the column clears the panel, never past the left margin', () => {
  const shift = (col, left) => m('panelShift')(col, left);
  assert.equal(shift({ left: 300, right: 500 }, 700), 0);
  assert.equal(shift({ left: 300, right: 684 }, 700), 0);
  assert.equal(shift({ left: 300, right: 685 }, 700), 1);
  assert.equal(shift({ left: 300, right: 780 }, 700), 96);
  assert.equal(shift({ left: 90, right: 780 }, 700), 58);
  assert.equal(shift({ left: 20, right: 780 }, 700), 0);
});

const L = (d, h = 0, mi = 0) => new Date(2026, 2, d, h, mi).getTime();
const runMs = (node, step, round, s, e, outcome, extra = {}) => ({
  node, step, round, start: new Date(s).toISOString(), end: e === null ? null : new Date(e).toISOString(), outcome, harness: 'claude', model: 'sonnet', tier: 'standard', wave: 1, ...extra,
});
const day = (ms) => new Date(ms).toLocaleDateString('en-CA');
const flat = (ids) => estate([container('S', 'spec', null, ids), ...ids.map((id) => task(id, 'S', 'IMPLEMENTING', [[1, 'implement', 'running']]))], [], []);

test('figures names each day by its local date, groups runs by their start and lands by their end', () => {
  const E = flat(['t1', 't2']);
  E.meta.now = new Date(L(14)).toISOString();
  E.runs = [
    runMs('t1', 'implement', 1, L(10, 22), L(13, 2), 'complete'),
    runMs('t1', 'implement', 2, L(11, 9), L(11, 10), 'complete'),
    runMs('t2', 'implement', 1, L(11, 11), L(11, 11, 30), 'complete'),
    runMs('t2', 'review', 1, L(11, 12), L(11, 12, 10), 'approve'),
    runMs('t1', 'merge', 1, L(11, 13), L(12, 2), 'merged'),
    runMs('t2', 'merge', 1, L(12, 3), L(12, 4), 'merged'),
  ];
  const F = m('figures')({ from: L(10, 12), to: L(13) }, {}, E);
  assert.deepEqual(j(F.days), ['2026-03-10', '2026-03-11', '2026-03-12', '2026-03-13']);
  assert.equal(day(L(12, 2)), '2026-03-12');
  assert.deepEqual(j(F.byDayStep), {
    '2026-03-10': { implement: L(13) - L(10, 22) },
    '2026-03-11': { implement: 90 * MIN, review: 10 * MIN, merge: 13 * 60 * MIN },
    '2026-03-12': { merge: 60 * MIN },
  });
  assert.deepEqual(j(F.landDay), { '2026-03-12': 2 });
  const early = m('figures')({ from: L(5, 12), to: L(5, 13) }, {}, E);
  assert.deepEqual(j(early.days), ['2026-03-05']);
  const late = m('figures')({ from: L(10, 23), to: L(11, 1) }, undefined, E);
  assert.deepEqual(j(late.days), ['2026-03-10', '2026-03-11']);
});

test('figures merges nested and overlapping runs into busy time and drops a run of no length', () => {
  const E = flat(['x']);
  E.runs = [
    run('x', 'implement', 1, 100, 200, 'complete'),
    run('x', 'implement', 2, 110, 120, 'complete'),
    run('x', 'implement', 3, 150, 260, 'complete'),
    run('x', 'review', 1, 300, 300, 'approve'),
    run('x', 'fix', 1, 400, 410, 'complete'),
  ];
  const F = m('figures')(ALL, {}, E);
  assert.equal(F.busy, 170 * MIN);
  assert.equal(F.agent, 230 * MIN);
  assert.deepEqual(j(F.byStep), { implement: [220 * MIN, 3], fix: [10 * MIN, 1] });
});

test('figures lands each node once at its last landing, in the window, with its lead time and first-pass reviews', () => {
  const E = estate(
    [
      container('S', 'spec', null, ['P']),
      container('P', 'plan', 'S', ['t1', 't2', 't3', 't4']),
      ...['t1', 't2', 't3', 't4'].map((id) => task(id, 'P', 'IMPLEMENTING', [[1, 'implement', 'done']])),
    ],
    [
      run('t2', 'implement', 1, 5, 20, 'complete'),
      run('t1', 'implement', 1, 10, 30, 'complete'),
      run('t3', 'implement', 1, 15, 25, 'complete'),
      run('t2', 'review', 1, 21, 24, 'approve'),
      run('t2', 'merge', 1, 25, 35, 'merged'),
      run('t3', 'review', 1, 26, 27, 'reject'),
      run('t3', 'review', 2, 28, 29, 'approve'),
      run('t1', 'merge', 1, 40, 50, 'merged'),
      run('t1', 'implement', 2, 60, 70, 'complete'),
      run('t1', 'merge', 2, 80, 90, 'merged'),
      run('t1', 'implement', 3, 100, 110, 'complete'),
      run('t3', 'merge', 1, 500, 510, 'merged'),
      run('t4', 'merge', 1, 200, 210, 'release'),
      run('t4', 'review', 1, 220, 230, 'merged'),
      run('S', 'merge', 1, 300, 310, 'merged'),
      run('t4', 'review', 2, 1200, 1210, 'approve'),
    ],
    [],
    { now: at(2000) },
  );
  E.runs.sort((p, q) => Date.parse(p.start) - Date.parse(q.start));
  const w = (from, to, f = {}) => m('figures')({ from: T0 + from * MIN, to: T0 + to * MIN }, f, E);
  const ids = (F) => j(F.lands.map((r) => r.node));
  const full = w(0, 1000);
  assert.deepEqual(ids(full), ['t2', 't1', 'S', 't3']);
  assert.deepEqual(j(full.lead.map((x) => [x.id, x.v])), [['t3', 495 * MIN], ['S', 305 * MIN], ['t1', 80 * MIN], ['t2', 30 * MIN]]);
  assert.deepEqual(j(full.lead[2].segs), [
    ['implement', 20 * MIN], ['wait', 10 * MIN], ['merge', 10 * MIN], ['wait', 10 * MIN], ['implement', 10 * MIN], ['wait', 10 * MIN], ['merge', 10 * MIN],
  ]);
  assert.deepEqual(j(full.lead[1]), { id: 'S', kind: 'spec', v: 305 * MIN, segs: [['tasks', 295 * MIN], ['merge', 10 * MIN]] });
  assert.equal(full.medOf('task'), 80 * MIN);
  assert.equal(full.medOf('spec'), 305 * MIN);
  assert.equal(full.medOf('plan'), null);
  assert.deepEqual(j(full.fp), [1, 3]);
  const head = w(0, 100);
  assert.deepEqual(ids(head), ['t2', 't1']);
  assert.deepEqual(j(head.lead.map((x) => x.id)), ['t1', 't2']);
  assert.equal(head.medOf('task'), 30 * MIN);
  assert.deepEqual(ids(w(45, 100)), ['t1']);
  assert.deepEqual(j(w(45, 100).fp), [0, 0]);
  assert.ok(w(0, 1000, { sp: ['S'] }).rs.some((x) => x.r.node === 'S'));
});

test('figures leaves a run without a harness, model or tier out of the groups it has none for', () => {
  const E = flat(['x']);
  E.runs = [
    run('x', 'implement', 1, 10, 20, 'complete', { model: null }),
    run('x', 'implement', 2, 30, 50, 'complete', { harness: null, model: null, tier: null }),
    run('x', 'implement', 3, 60, 90, 'complete', { tier: null }),
  ];
  const F = m('figures')(ALL, {}, E);
  assert.deepEqual(j(F.byHarn), { claude: { t: 40 * MIN, n: 2, models: ['sonnet'], tiers: ['standard'] } });
  assert.deepEqual(j(F.byTier), { standard: [10 * MIN, 1] });
  assert.deepEqual(j(F.byStep), { implement: [60 * MIN, 3] });
});

test('figures lists decisions longest first, clamps idle at 0 and reads 0 longest with none open', () => {
  const E = flat(['x']);
  E.decisions = [
    decision('q1', 'open', [], 400, null),
    decision('q2', 'open', [], 100, null),
    decision('a1', 'answered', [], 10, 40),
    decision('a0', 'answered', [], -100, -50),
  ];
  const F = m('figures')(ALL, undefined, E);
  assert.deepEqual(j(F.waits.map((x) => [x.d.id, x.v])), [['q2', 500 * MIN], ['q1', 200 * MIN], ['a1', 30 * MIN]]);
  assert.equal(F.longest, 500 * MIN);
  assert.equal(F.open, 2);
  const after = m('figures')({ from: T0 + 700 * MIN, to: T0 + 800 * MIN }, {}, E);
  assert.equal(after.idle, 0);
  E.decisions = [decision('a1', 'answered', [], 10, 40)];
  assert.equal(m('figures')(ALL, {}, E).longest, 0);
});

test('lanes keeps a run touching the window edge, drops one past it and shows a container with a run of its own', () => {
  const E = estate(
    [
      container('S', 'spec', null, ['P1', 'P2']),
      container('P1', 'plan', 'S', ['t1', 't2']),
      container('P2', 'plan', 'S', []),
      task('t1', 'P1', 'IMPLEMENTING', []),
      task('t2', 'P1', 'IMPLEMENTING', []),
    ],
    [run('t1', 'implement', 1, 10, 20, 'complete'), run('P2', 'merge', 1, 30, 40, 'merged'), run('t2', 'implement', 1, 100, 110, 'complete')],
    [],
  );
  const L2 = m('lanes')({ from: T0 + 20 * MIN, to: T0 + 30 * MIN }, undefined, E);
  assert.deepEqual(j(L2.lanes.map((l) => [l.id, l.depth, l.grp, l.runs.length])), [['S', 0, true, 0], ['P1', 1, true, 0], ['t1', 2, false, 1], ['P2', 1, true, 1]]);
});

test('every function runs over the seeded full estate', () => {
  const E = seeded('full').estate;
  current = E;
  const ts = (id) => m('taskState')(E.nodes[id], E);
  assert.deepEqual(
    ['implementing', 'reviewing', 'fixing', 'merging', 'held', 'failing', 'queued', 'blocked', 'waiting', 'landed', 'ready'].map((s) => ts(`S1-P1-${s}`)),
    ['implement', 'review', 'fix', 'merge', 'held', 'failed', 'wait-merge', 'blocked', 'waiting', 'done', 'ready'],
  );
  assert.equal(m('nodeState')(E.nodes.S1, E), 'failed');
  assert.equal(m('nodeState')(E.nodes.OLD, E), 'abandoned');
  assert.deepEqual(j(m('attention')(E.nodes.S1, E)), { waiting: 2, held: 1, findings: 1, failed: 0 });
  assert.deepEqual(j(m('progress')(E.nodes.S1, E)), [2, 16]);
  // The seeded steps ran one after another, so each is its own wave, so the finished steps fill the waves before the first scheduled one and the span ends later than it would with parallel runs.
  assert.deepEqual(j(m('span')(E.nodes.S1, E)), [1, 30]);
  assert.deepEqual(j(m('stripCells')(E.nodes['S1-P1-fixing'], E).map((c) => [c.k, c.s])), [
    ['implement', 'done'],
    ['review', 'findings'],
    ['fix', 'fix'],
    ['merge', 'pending'],
    ['merge-target', 'pending'],
  ]);
  const win = { from: Date.parse(E.meta.now) - 86400000, to: Date.parse(E.meta.now) };
  const F = m('figures')(win, {}, E);
  assert.equal(F.rs.length, 46);
  assert.equal(F.byStep.merge[1], 9);
  assert.equal(F.lands.length, 7);
  assert.deepEqual(j(F.lead.map((x) => x.kind).sort()), ['plan', 'plan', 'spec', 'task', 'task', 'task', 'task']);
  assert.equal(F.landEnded.length, 7);
  assert.equal(F.landParked.length, 1);
  assert.equal(F.slowLand.length, 9);
  assert.equal(F.slowRows.length, 5);
  assert.equal(F.open, 2);
  assert.ok(F.agent > 0 && F.par >= 1);
  const L = m('lanes')(win, {}, E);
  assert.equal(L.lanes[0].id, 'S1');
  assert.ok(L.lanes.some((l) => l.id === 'S1-P1-landed' && l.runs.length === 4));
});

test('tasksOf leaves out deferred, abandoned and superseded tasks, so the plan reads ready', () => {
  const E = estate(
    [
      container('P', 'plan', null, ['r', 'x', 'y', 'z']),
      task('r', 'P', 'READY', [[1, 'implement', 'planned']]),
      task('x', 'P', 'ABANDONED', [[1, 'implement', 'planned']]),
      task('y', 'P', 'DEFERRED', [[1, 'implement', 'planned']]),
      task('z', 'P', 'SUPERSEDED', [[1, 'implement', 'planned']]),
    ],
    [],
    [],
  );
  assert.deepEqual(j(m('tasksOf')('P', E).map((t) => t.id)), ['r']);
  assert.deepEqual(j(m('tasksOf')('x', E).map((t) => t.id)), ['x']);
  assert.equal(m('nodeState')(E.nodes.P, E), 'ready');
});

test('a plan reads its stored status, and a plan with a done and a deferred task reads done by the rollup', () => {
  const E = estate(
    [
      { ...container('A', 'plan', null, ['a']), status: 'DONE' },
      task('a', 'A', 'ABANDONED', [[1, 'implement', 'planned']]),
      container('B', 'plan', null, ['b1', 'b2']),
      task('b1', 'B', 'DONE', []),
      task('b2', 'B', 'DEFERRED', [[1, 'implement', 'planned']]),
    ],
    [],
    [],
  );
  assert.equal(m('nodeState')(E.nodes.A, E), 'done');
  assert.equal(m('nodeState')(E.nodes.B, E), 'done');
});

test('a stored end status reads as its end state on a task, a plan and a spec, before runs, decisions and children', () => {
  const ends = { DONE: 'done', ABANDONED: 'abandoned', SUPERSEDED: 'superseded', DEFERRED: 'deferred' };
  for (const [status, state] of Object.entries(ends)) {
    const E = estate(
      [
        container('S', 'spec', null, ['P'], { status }),
        container('P', 'plan', 'S', ['t', 'f'], { status }),
        task('t', 'P', status, [[1, 'implement', 'running']], { state: 'BLOCKED_BY_X' }),
        task('f', 'P', 'FAILED', []),
      ],
      [run('t', 'implement', 1, 10, null, null), run('P', 'merge', 1, 10, null, null)],
      [decision('d', 'open', ['t', 'P', 'S'], 5, null)],
    );
    for (const id of ['S', 'P', 't']) assert.equal(m('nodeState')(E.nodes[id], E), state, `${id} ${status}`);
  }
});

test('an archived node reads its stored status, and a container with no live task and no end status reads ready', () => {
  const E = estate(
    [
      container('S', 'spec', null, ['P']),
      container('P', 'plan', 'S', []),
      container('Q', 'plan', null, []),
    ],
    [],
    [],
  );
  assert.equal(m('nodeState')(E.nodes.S, E), 'ready');
  assert.equal(m('nodeState')(E.nodes.P, E), 'ready');
  assert.equal(m('nodeState')(E.nodes.Q, E), 'ready');
});

test('a dependent of a superseded task is not blocked by it', () => {
  const E = estate(
    [
      container('S', 'spec', null, ['P']),
      container('P', 'plan', 'S', ['sup', 'rdy', 'a', 'b']),
      task('sup', 'P', 'SUPERSEDED', []),
      task('rdy', 'P', 'READY', [[1, 'implement', 'planned']]),
      task('a', 'P', 'READY', [[1, 'implement', 'planned']], { deps: ['sup'] }),
      task('b', 'P', 'READY', [[1, 'implement', 'planned']], { deps: ['rdy'] }),
    ],
    [],
    [],
  );
  assert.equal(m('taskState')(E.nodes.a, E), 'ready');
  assert.equal(m('taskState')(E.nodes.b, E), 'blocked');
});

test('specFinished holds for DONE, ABANDONED and SUPERSEDED only', () => {
  const finished = (status) => m('specFinished')({ status });
  assert.deepEqual(['DONE', 'ABANDONED', 'SUPERSEDED'].map(finished), [true, true, true]);
  assert.deepEqual(['READY', 'IMPLEMENTING', 'FAILED', 'DEFERRED'].map(finished), [false, false, false, false]);
});

test('lanes draws the lane of an abandoned task that ran', () => {
  const E = estate(
    [container('S', 'spec', null, ['P']), container('P', 'plan', 'S', ['t']), task('t', 'P', 'ABANDONED', [])],
    [run('t', 'implement', 1, 10, 20, 'release')],
    [],
  );
  assert.deepEqual(j(m('lanes')(ALL, {}, E).lanes.map((l) => [l.id, l.runs.length])), [['S', 0], ['P', 0], ['t', 1]]);
});

test('figures and lanes end an open run at the page clock, not at meta.now', () => {
  const E = work();
  const open = (win, f = {}) => m('figures')(win, f, E).agent;
  const win = { from: T0 + 650 * MIN, to: T0 + 900 * MIN };
  const lanesAt = () => j(m('lanes')(win, {}, E).lanes.map((l) => l.id));
  const before = { agent: open(win), lanes: lanesAt() };
  skew = 70 * MIN;
  try {
    assert.equal(open(win) - before.agent, 2 * 20 * MIN);
    assert.notDeepEqual(lanesAt(), before.lanes);
  } finally {
    skew = 0;
  }
});

const sec = (n) => new Date(T0 + n * 1000).toISOString();
const landing = (state, phases, extra = {}) => ({ id: 'land-1', node: 'N', state, started_at: sec(0), ended_at: null, phases, ...extra });
const phase = (step, s, e, outcome, parts = []) => ({ step, started_at: sec(s), ended_at: e === null ? null : sec(e), outcome, parts });
const part = (name, seconds, extra = {}) => ({ name, started_at: sec(1), seconds, ok: true, timed_out: false, served: null, lock: null, ...extra });

test('mdlLanding sums the phases, parks after a stop for an agent, and takes gate and lock from the parts', () => {
  const job = landing('needs_agent', [
    phase('start', 0, 10, 'gate'),
    phase('gate', 10, 30, 'needs_agent', [part('gate_tip', 12), part('gate_base', 3, { served: 'ran' }), part('gate_rerun', 5), part('lock_wait', 2, { lock: 'branch' })]),
  ]);
  const l = m('mdlLanding')(job, T0 + 100 * 1000);
  assert.deepEqual(j({ active: l.active, parked: l.parked, gate: l.gate, lock: l.lock }), { active: 30000, parked: 70000, gate: 20000, lock: 2000 });
  assert.deepEqual(j({ id: l.id, node: l.node, state: l.state, s: l.s, e: l.e }), { id: 'land-1', node: 'N', state: 'needs_agent', s: T0, e: null });
  assert.deepEqual(j(l.phases.map((p) => [p.k, p.outcome, p.parts.length])), [['start', 'gate', 0], ['gate', 'needs_agent', 4]]);
  assert.deepEqual(j(l.phases[1].parts.map((p) => [p.name, p.ms, p.served, p.lock])), [['gate_tip', 12000, null, null], ['gate_base', 3000, 'ran', null], ['gate_rerun', 5000, null, null], ['lock_wait', 2000, null, 'branch']]);
});

test('mdlLanding parks a resumed job until its next phase and an ended one until its end, and counts a running open phase to now only', () => {
  const resumed = landing('succeeded', [phase('gate', 0, 10, 'needs_agent'), phase('gate', 40, 50, 'succeeded')], { ended_at: sec(50) });
  const expired = landing('expired', [phase('gate', 0, 10, 'needs_agent')], { ended_at: sec(25) });
  const stopped = landing('failed', [phase('gate', 0, 10, 'needs_agent')]);
  const running = landing('running', [phase('gate', 10, null, null)]);
  const halted = landing('expired', [phase('gate', 10, null, null)]);
  const now = T0 + 500 * 1000;
  assert.equal(m('mdlLanding')(resumed, now).parked, 30000);
  assert.equal(m('mdlLanding')(expired, now).parked, 15000);
  assert.equal(m('mdlLanding')(stopped, now).parked, 0);
  assert.equal(m('mdlLanding')(running, T0 + 40 * 1000).active, 30000);
  assert.equal(m('mdlLanding')(halted, T0 + 40 * 1000).active, 0);
});

test('mdlLanding holds nothing for a job with no phases or no such part, never 0', () => {
  const bare = m('mdlLanding')(landing('running', [], { started_at: null }), T0);
  assert.deepEqual(j({ s: bare.s, active: bare.active, parked: bare.parked, gate: bare.gate, lock: bare.lock }), { s: null, active: null, parked: null, gate: null, lock: null });
  const ungated = m('mdlLanding')(landing('succeeded', [phase('start', 0, 5, 'gate')], { ended_at: sec(5) }), T0);
  assert.deepEqual(j({ active: ungated.active, gate: ungated.gate, lock: ungated.lock }), { active: 5000, gate: null, lock: null });
  const open = m('mdlLanding')(landing('running', [phase('gate', 0, null, null, [part('gate_tip', null)])]), T0);
  assert.equal(open.gate, 0);
});

const entry = (id, node, state, phases, extra = {}) => ({ id, node, repo: 'core', target: 'main', state, started_at: phases.length ? phases[0].started_at : null, ended_at: null, phases, rows: [], ...extra });
const row = (node, key, s, seconds, passed = true) => ({ node, row_key: key, label: `test_command ${key}`, started_at: at(s), seconds, passed, timed_out: false });
const mp = (step, s, e, outcome, parts = []) => ({ step, started_at: at(s), ended_at: e === null ? null : at(e), outcome, parts: parts.map(([name, secs]) => ({ name, started_at: at(s), seconds: secs, ok: true, timed_out: false, served: null, lock: null })) });

// Two tasks and a plan. `a` lands 82 to 88 inside its merge run 80 to 90; `b` lands 100 to 110 and is
// parked between its two phases; `p` has a parked landing now.
function landed() {
  const E = estate(
    [
      container('S', 'spec', null, ['P']),
      container('P', 'plan', 'S', ['a', 'b']),
      task('a', 'P', 'DONE', [[1, 'merge', 'done']]),
      task('b', 'P', 'DONE', [[1, 'merge', 'done']]),
    ],
    [
      run('a', 'implement', 1, 10, 40, 'complete'),
      run('a', 'merge', 1, 80, 90, 'merged'),
      run('b', 'merge', 1, 100, 120, 'merged'),
    ],
    [],
  );
  E.merges = [
    entry('l-a', 'a', 'succeeded', [mp('start', 82, 83, 'gate', [['lock_wait', 30]]), mp('gate', 83, 88, 'succeeded', [['gate_tip', 120], ['gate_base', 60]])], { ended_at: at(88), rows: [row('a', 'k1', 85, 12), row('a', 'k2', 86, 3, false)] }),
    entry('l-b', 'b', 'own_defect', [mp('gate', 100, 102, 'needs_agent'), mp('gate', 110, 111, 'own_defect')], { ended_at: at(111), rows: [row('b', 'k1', 100, 40)] }),
    entry('l-p', 'P', 'needs_agent', [mp('verify', 130, 131, 'needs_agent')]),
  ];
  return E;
}

test('agent time leaves out the landing phases and the merge lead splits into the agent and the landing', () => {
  const E = landed();
  const F = m('figures')({ from: T0, to: T0 + 600 * MIN }, {}, E);
  assert.deepEqual(j(F.rs.filter((x) => x.r.node === 'a' && x.r.step === 'merge').map((x) => [x.s - T0, x.e - T0])), [[80 * MIN, 82 * MIN], [88 * MIN, 90 * MIN]]);
  assert.deepEqual(j(F.rs.filter((x) => x.r.node === 'b').map((x) => [x.s - T0, x.e - T0])), [[102 * MIN, 110 * MIN], [111 * MIN, 120 * MIN]]);
  assert.equal(F.byStep.merge[0], (4 + 17) * MIN);
  assert.deepEqual(j(F.lead.find((x) => x.id === 'a').segs), [['implement', 30 * MIN], ['wait', 40 * MIN], ['merge', 4 * MIN], ['merge-job', 6 * MIN]]);
});

test('a landing hands from phase to phase without a piece of agent time, and a run split by its landing counts once', () => {
  const E = landed();
  const phases = [mp('start', 82, 83, 'gate'), mp('gate', 83, 88, 'succeeded')];
  phases[0].ended_at = new Date(T0 + 83 * MIN + 0.9).toISOString();
  phases[1].started_at = new Date(T0 + 83 * MIN + 1.1).toISOString();
  E.merges = [entry('l-h', 'a', 'succeeded', phases, { ended_at: at(88) })];
  E.runs = E.runs.filter((r) => r.node === 'a' && r.step === 'merge');
  const F = m('figures')({ from: T0, to: T0 + 600 * MIN }, {}, E);
  assert.deepEqual(j(F.rs.map((x) => [x.s - T0, x.e - T0])), [[80 * MIN, 82 * MIN], [88 * MIN, 90 * MIN]]);
  assert.equal(F.byStep.merge[1], 1);
  assert.equal(F.byHarn.claude.n, 1);
  assert.equal(F.byTier.standard[1], 1);
});

test('figures reads the landings: ended by end state, parked apart, the medians, the day bars and the slowest', () => {
  const E = landed();
  const F = m('figures')({ from: T0, to: T0 + 600 * MIN }, {}, E);
  assert.deepEqual(j(F.landEnded.map((l) => [l.id, l.state])), [['l-a', 'succeeded'], ['l-b', 'own_defect']]);
  assert.deepEqual(j(F.landParked.map((l) => l.id)), ['l-p']);
  assert.equal(F.landMed, 6 * MIN);
  assert.equal(F.gateMed, 180 * 1000);
  assert.deepEqual(j(F.slowLand.map((l) => [l.id, l.active])), [['l-a', 6 * MIN], ['l-b', 3 * MIN], ['l-p', MIN]]);
  assert.deepEqual(j(F.landingMsDay), { [F.days[0]]: 10 * MIN });
  assert.deepEqual(j(F.slowRows.map((g) => [g.node, g.label, g.n, g.max, g.fails])), [['b', 'test_command k1', 1, 40, 0], ['a', 'test_command k1', 1, 12, 0], ['a', 'test_command k2', 1, 3, 1]]);
  const none = m('figures')({ from: T0, to: T0 + 600 * MIN }, { h: ['claude'] }, E);
  assert.deepEqual([none.landEnded.length, none.slowLand.length, none.slowRows.length, none.landMed, none.gateMed], [0, 0, 0, null, null]);
  assert.equal(m('figures')({ from: T0, to: T0 + 600 * MIN }, { k: ['implement'] }, E).slowLand.length, 0);
  assert.deepEqual(j(m('figures')({ from: T0, to: T0 + 600 * MIN }, { k: ['merge'], pl: ['P'] }, E).slowLand.map((l) => l.id)), ['l-a', 'l-b', 'l-p']);
  assert.deepEqual(j(m('figures')({ from: T0, to: T0 + 600 * MIN }, { sp: ['Z'] }, E).slowLand), []);
  const late = m('figures')({ from: T0 + 95 * MIN, to: T0 + 600 * MIN }, {}, E);
  assert.deepEqual(j(late.landEnded.map((l) => l.id)), ['l-b']);
  assert.deepEqual(j(late.slowRows.map((g) => g.node)), ['b']);
  assert.deepEqual(j(late.landingMsDay), { [late.days[0]]: 4 * MIN });
  assert.deepEqual(j(m('figures')({ from: T0, to: T0 + 101 * MIN }, {}, E).landingMsDay), { [late.days[0]]: 8 * MIN });
  const resumed = landed();
  resumed.merges.push(entry('l-r', 'a', 'needs_agent', [mp('gate', 140, 141, 'needs_agent')], { ended_at: at(150) }));
  const R = m('figures')({ from: T0, to: T0 + 600 * MIN }, {}, resumed);
  assert.deepEqual(j(R.landParked.map((l) => l.id)), ['l-p']);
});

test('a container lead entry starts at the first run in its subtree and each kind has its own median', () => {
  const E = landed();
  E.runs.push(run('P', 'merge', 1, 200, 210, 'merged'));
  E.runs.sort((p, q) => Date.parse(p.start) - Date.parse(q.start));
  const F = m('figures')({ from: T0, to: T0 + 600 * MIN }, {}, E);
  assert.deepEqual(j(F.lead.find((x) => x.id === 'P')), { id: 'P', kind: 'plan', v: 200 * MIN, segs: [['tasks', 190 * MIN], ['merge', 10 * MIN]] });
  assert.deepEqual(j(['task', 'plan', 'spec'].map((k) => F.medOf(k))), [20 * MIN, 200 * MIN, null]);
});

test('the landing keys read as themselves when the map lacks them', () => {
  assert.deepEqual(j(m('lkStep')('rebase')), ['rebase', 'var(--grey)']);
  assert.deepEqual(j(m('lkPart')('rebase')), ['rebase', null]);
  assert.equal(m('lkState')('stuck')[2], 'stuck');
  const l = m('mdlLanding')(entry('l', 'a', 'succeeded', [mp('rebase', 0, 1, 'succeeded', [['rebase_part', 5]])], { ended_at: at(1) }), T0);
  assert.deepEqual(j([l.active, l.gate, l.lock]), [MIN, null, null]);
});

test('a stuck planned step reads stuck only after failed, waiting and a live run, and a container ranks stuck last', () => {
  const stuck = [[null, 'merge', 'stuck']];
  const E = estate(
    [
      container('S', 'spec', null, ['P'], { sched: [[null, 'merge', 'stuck']] }),
      container('P', 'plan', 'S', ['f', 'w', 'r', 's'], { sched: [[null, 'merge', 'stuck']] }),
      container('Q', 'plan', 'S', ['r2', 's2'], { sched: [[null, 'merge', 'stuck']] }),
      task('r2', 'Q', 'IMPLEMENTING', [[7, 'implement', 'running']]),
      task('s2', 'Q', 'READY', stuck),
      task('f', 'P', 'FAILED', [[null, 'investigate', 'stuck']]),
      task('w', 'P', 'READY', stuck),
      task('r', 'P', 'IMPLEMENTING', [[7, 'implement', 'running'], [null, 'merge', 'stuck']]),
      task('s', 'P', 'READY', stuck),
    ],
    [run('r', 'implement', 1, 100, null, 'running'), run('r2', 'implement', 1, 100, null, 'running')],
    [decision('d1', 'open', ['w'], 10, null)],
  );
  const ts = (id) => m('taskState')(E.nodes[id], E);
  assert.deepEqual(['f', 'w', 'r', 's'].map(ts), ['queued-investigate', 'waiting', 'implement', 'stuck']);
  assert.equal(m('nodeState')(E.nodes.P, E), 'waiting');
  assert.equal(m('nodeState')(E.nodes.Q, E), 'stuck');
});

test('span skips a node with no wave and mapSpan puts it in the row past the last wave', () => {
  const stuck = [[null, 'merge', 'stuck']];
  const E = estate(
    [
      container('S', 'spec', null, ['P', 'Q'], {}),
      container('P', 'plan', 'S', ['a', 'b'], {}),
      container('Q', 'plan', 'S', ['c'], {}),
      task('a', 'P', 'READY', [[2, 'implement', 'done'], [null, 'merge', 'stuck']]),
      task('b', 'P', 'READY', [[3, 'implement', 'planned']]),
      task('c', 'Q', 'READY', stuck),
    ],
    [],
    [],
  );
  E.meta.total = 4;
  assert.deepEqual(j(m('span')(E.nodes.P, E)), [2, 3]);
  assert.equal(m('span')(E.nodes.c, E), null);
  assert.equal(m('span')(E.nodes.Q, E), null);
  assert.deepEqual(j(m('mapSpan')(E.nodes.a, E)), [2, 5]);
  assert.deepEqual(j(m('mapSpan')(E.nodes.c, E)), [5, 5]);
});
