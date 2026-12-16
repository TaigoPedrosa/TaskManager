import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { loadPage } from './dom.mjs';

let current = null;
const ctx = vm.createContext({ store: { now: () => Date.parse(current.meta.now) } });
vm.runInContext(fs.readFileSync(new URL('../../src/taskmanager/web/static/js/model.js', import.meta.url), 'utf8'), ctx);
const m = (name) => vm.runInContext(name, ctx);
const j = (x) => JSON.parse(JSON.stringify(x));

const T0 = Date.parse('2026-03-10T00:00:00.000Z');
const at = (min) => new Date(T0 + min * 60000).toISOString();

function task(id, parent, status, sched, extra = {}) {
  return { id, kind: 'task', status, parent, children: [], deps: [], review: false, fix: false, merge: null, sched, findings_open: 0, verify_failing: 0, ...extra };
}
function container(id, kind, parent, children, sched, extra = {}) {
  return { id, kind, status: 'READY', parent, children, deps: [], review: true, fix: true, merge: null, sched, findings_open: 0, verify_failing: 0, ...extra };
}
function run(node, step, round, s, e, outcome) {
  return { node, step, round, start: at(s), end: e === null ? null : at(e), outcome, harness: 'claude', model: 'sonnet', tier: 'standard', wave: 1 };
}
function decision(id, holds) {
  return { id, state: 'open', holds, raised: at(1), at: null, spec: 'S' };
}
const DONE_TASK = (id) => task(id, 'P', 'DONE', [[1, 'implement', 'done']]);

function world({ sched, runs = [], status = 'READY', state, tasks = [DONE_TASK('a')], decisions = [], id = 'P' } = {}) {
  const nodes = [container('S', 'spec', null, [id], []), container(id, 'plan', 'S', tasks.map((t) => t.id), sched, { status, state }), ...tasks];
  current = { meta: { now: at(600), wave: 7, specs: ['S'] }, nodes: Object.fromEntries(nodes.map((n) => [n.id, n])), runs, decisions, merges: [] };
  return current;
}
const rowOf = (E, step, id = 'P') => m('ownSteps')(E.nodes[id], E).find((r) => r.step === step);
const stateOf = (E, step) => m('stepRowState')(rowOf(E, step), E);

test('a plan reviewed twice with a fix between has one review row and one fix row', () => {
  const E = world({
    sched: [[2, 'review', 'done'], [3, 'fix', 'done'], [4, 'review', 'done']],
    runs: [run('P', 'review', 1, 10, 20, 'reject'), run('P', 'fix', 1, 30, 40, 'complete'), run('P', 'review', 2, 50, 60, 'approve'), run('a', 'review', 1, 5, 6, 'approve')],
  });
  const rows = j(m('ownSteps')(E.nodes.P, E));
  assert.deepEqual(rows.map((r) => [r.id, r.of, r.step]), [['P-REVIEW', 'P', 'review'], ['P-FIX', 'P', 'fix']]);
  assert.equal(rows[0].sched.length, 2);
  assert.deepEqual(rows[0].runs.map((r) => r.step), ['review', 'review']);
  assert.equal(rows[1].sched.length, 1);
  assert.equal(rows[1].runs.length, 1);
});

test('a container with no review, fix or investigate instance has no rows', () => {
  const E = world({ sched: [[5, 'merge', 'planned']] });
  assert.deepEqual(j(m('ownSteps')(E.nodes.P, E)), []);
});

test('an investigate row follows review and fix, on a spec as on a plan', () => {
  const E = world({ sched: [[2, 'investigate', 'planned'], [3, 'fix', 'planned'], [4, 'review', 'planned']] });
  assert.deepEqual(j(m('ownSteps')(E.nodes.P, E).map((r) => r.id)), ['P-REVIEW', 'P-FIX', 'P-INVESTIGATE']);
  assert.deepEqual(j(m('ownSteps')(E.nodes.S, E)), []);
  E.nodes.S.sched = [[1, 'review', 'planned']];
  assert.deepEqual(j(m('ownSteps')(E.nodes.S, E).map((r) => r.id)), ['S-REVIEW']);
});

test('a live run of the row step reads the step', () => {
  const E = world({ sched: [[2, 'review', 'running']], runs: [run('P', 'review', 1, 10, null, 'running')] });
  assert.equal(stateOf(E, 'review'), 'review');
});

test('a live held run reads held', () => {
  const E = world({ sched: [[2, 'review', 'running']], runs: [run('P', 'review', 1, 10, null, 'held')] });
  assert.equal(stateOf(E, 'review'), 'held');
});

test('a stored ABANDONED, SUPERSEDED or DEFERRED container reads that end key on an unfinished row', () => {
  for (const [status, key] of [['ABANDONED', 'abandoned'], ['SUPERSEDED', 'superseded'], ['DEFERRED', 'deferred']]) {
    assert.equal(stateOf(world({ sched: [[2, 'review', 'planned']], status }), 'review'), key);
  }
});

test('every instance done reads done, even under an ended container', () => {
  assert.equal(stateOf(world({ sched: [[2, 'review', 'done'], [3, 'review', 'done']] }), 'review'), 'done');
  assert.equal(stateOf(world({ sched: [[2, 'review', 'done']], status: 'ABANDONED' }), 'review'), 'done');
});

test('an open decision holding the container reads waiting once its tasks are done', () => {
  const E = world({ sched: [[2, 'review', 'planned']], decisions: [decision('q', ['P'])] });
  assert.equal(stateOf(E, 'review'), 'waiting');
});

test('an open decision holding only the parent spec does not read waiting', () => {
  const E = world({ sched: [[2, 'review', 'planned']], decisions: [decision('q', ['S'])] });
  assert.equal(stateOf(E, 'review'), 'queued-review');
});

test('a BLOCKED_BY state on the container reads blocked', () => {
  const E = world({ sched: [[2, 'review', 'planned']], state: 'BLOCKED_BY_DEPS' });
  assert.equal(stateOf(E, 'review'), 'blocked');
});

test('the next planned own step reads queued with its step', () => {
  const E = world({ sched: [[2, 'review', 'done'], [3, 'fix', 'planned']] });
  assert.equal(stateOf(E, 'fix'), 'queued-fix');
});

test('a planned review while a task under the container is open reads pending', () => {
  const E = world({ sched: [[2, 'review', 'planned']], tasks: [task('a', 'P', 'IMPLEMENTING', [[1, 'implement', 'running']])] });
  assert.equal(stateOf(E, 'review'), 'pending');
});

test('a planned step that is not the next planned step reads pending', () => {
  const E = world({ sched: [[2, 'review', 'planned'], [3, 'fix', 'planned']] });
  assert.equal(stateOf(E, 'fix'), 'pending');
});

test('a task whose id equals a row id leaves the rows and their state unchanged', () => {
  const sched = [[2, 'review', 'planned']];
  const alone = world({ sched });
  const before = [j(m('ownSteps')(alone.nodes.P, alone)), stateOf(alone, 'review')];
  const E = world({ sched, tasks: [DONE_TASK('a'), DONE_TASK('P-REVIEW')] });
  assert.deepEqual([j(m('ownSteps')(E.nodes.P, E)), stateOf(E, 'review')], before);
});

test('pending reads Planned and draws the st-pending class', () => {
  const page = loadPage({ url: '/now' });
  assert.equal(page.run("STLAB('pending')"), 'Planned');
  assert.match(page.run("SI('pending')"), /class="ic st-pending"/);
});
