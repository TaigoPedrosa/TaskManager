process.env.TZ = 'Europe/Lisbon';

import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

let now = 0;
const ctx = vm.createContext({ store: { now: () => now } });
vm.runInContext(fs.readFileSync(new URL('../../src/taskmanager/web/static/js/model.js', import.meta.url), 'utf8'), ctx);
const m = (name) => vm.runInContext(name, ctx);
const j = (x) => JSON.parse(JSON.stringify(x));

const MIN = 60000;
const HOUR = 60 * MIN;
const local = (y, mo, d, h = 0, mi = 0) => new Date(y, mo - 1, d, h, mi).getTime();
const starts = (from, to, width) => j(m('buckets')(from, to, width));

test('buckets start on the local wall clock for each width', () => {
  const from = local(2026, 1, 14, 22, 10);
  const to = local(2026, 1, 15, 2, 20);
  assert.deepEqual(starts(from, to, '1d'), [local(2026, 1, 14), local(2026, 1, 15)]);
  assert.deepEqual(starts(from, to, '6h'), [local(2026, 1, 14, 18), local(2026, 1, 15)]);
  assert.deepEqual(starts(from, to, '1h'), [22, 23, 24, 25, 26].map((h) => local(2026, 1, 14, h)));
  assert.deepEqual(starts(from, to, '30m'), [0, 30, 60, 90, 120, 150, 180, 210, 240].map((mi) => local(2026, 1, 14, 22, mi)));
});

test('a daylight-saving day has a 23 or 25 hour 1d bucket and 6h buckets still start at 00, 06, 12 and 18', () => {
  for (const [day, hours] of [[[2026, 3, 29], 23], [[2026, 10, 25], 25]]) {
    const [y, mo, d] = day;
    const from = local(y, mo, d);
    const to = local(y, mo, d + 1) - 1;
    const [b] = starts(from, to, '1d');
    assert.equal((starts(from, local(y, mo, d + 1) + 1, '1d')[1] - b) / HOUR, hours);
    assert.deepEqual(starts(from, to, '6h'), [0, 6, 12, 18].map((h) => local(y, mo, d, h)));
  }
});

test('bucketOk refuses a width that makes over 200 buckets, and never refuses 1d', () => {
  const ok = (from, to, w) => m('bucketOk')(from, to, w);
  const end = local(2026, 1, 14, 10, 17);
  assert.equal(ok(end - 7 * 86400000, end, '1h'), true);
  assert.equal(ok(end - 7 * 86400000, end, '30m'), false);
  assert.equal(ok(end - 30 * 86400000, end, '6h'), true);
  assert.equal(ok(end - 30 * 86400000, end, '1d'), true);
  assert.equal(ok(end - 30 * 86400000, end, '1h'), false);
  assert.equal(ok(end - 250 * 86400000, end, '6h'), false);
  assert.equal(ok(end - 250 * 86400000, end, '1d'), true);
});

const run = (node, step, s, e, outcome) => ({ node, step, round: 1, start: new Date(s).toISOString(), end: new Date(e).toISOString(), outcome, harness: 'claude', model: 'sonnet', tier: 'standard', wave: 1 });
const task = (id) => ({ id, kind: 'task', status: 'DONE', parent: null, children: [], deps: [], review: false, fix: false, merge: null, sched: [], findings_open: 0, verify_failing: 0 });
const phase = (s, e) => ({ step: 'gate', started_at: new Date(s).toISOString(), ended_at: new Date(e).toISOString(), outcome: 'succeeded', parts: [] });
function estate(runs, merges = []) {
  return { meta: {}, nodes: { a: task('a'), b: task('b') }, runs, decisions: [], merges };
}

test('byBucketStep splits a run and a landing phase at the day edge and sums to the agent time and the phases', () => {
  const d1 = local(2026, 1, 14);
  const d2 = local(2026, 1, 15);
  now = local(2026, 1, 16);
  const E = estate(
    [run('a', 'review', d2 - 30 * MIN, d2 + 30 * MIN, 'approve')],
    [{ id: 'l', node: 'b', repo: 'core', target: 'main', state: 'succeeded', started_at: new Date(d2 - 10 * MIN).toISOString(), ended_at: new Date(d2 + 10 * MIN).toISOString(), phases: [phase(d2 - 10 * MIN, d2 + 10 * MIN)], rows: [] }],
  );
  const F = m('figures')({ from: d1, to: local(2026, 1, 15, 12) }, {}, E);
  const days = j(F.byBucketStep('1d'));
  assert.deepEqual(days.map((x) => [x.by.review, x.landing]), [[30 * MIN, 10 * MIN], [30 * MIN, 10 * MIN]]);
  assert.equal(days.reduce((n, x) => n + (x.by.review || 0), 0), F.agent);
  assert.equal(days.reduce((n, x) => n + x.landing, 0), 20 * MIN);
  assert.deepEqual(days.map((x) => [x.s, x.e]), [[d1, d2], [d2, local(2026, 1, 16)]]);
});

test('mergedPerBucket counts a merge in the hour its merge run ended in', () => {
  const t = local(2026, 1, 14, 10);
  now = local(2026, 1, 14, 20);
  const E = estate([run('a', 'merge', t - 20 * MIN, t + 10 * MIN, 'merged'), run('b', 'merge', t + 50 * MIN, t + 70 * MIN, 'merged')]);
  const F = m('figures')({ from: local(2026, 1, 14, 9), to: local(2026, 1, 14, 12) }, {}, E);
  const per = j(F.mergedPerBucket('1h'));
  assert.deepEqual(per.map((x) => x.n), [0, 1, 1]);
  assert.equal(per.reduce((n, x) => n + x.n, 0), F.lands.length);
});
