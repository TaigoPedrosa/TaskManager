import { test } from 'node:test'
import assert from 'node:assert/strict'

import { json, makeTm, runWave } from './harness.mjs'

const ARGS = { session: 's1', worktreeDir: '/wt', root: '/est' }
const T1 = { id: 'T1', kind: 'task', action: 'implement', model: 'claude-sonnet-5-5', repos: ['core'], requires: [], job: null, migration: false }
const node = (status, next_action, extra = {}) => ({ id: 'T1', kind: 'task', status, next_action, outcome: null, merge: 'spec', ...extra })
const claim = (action, extra = {}) =>
  json({ action, reason: null, model: 'claude-sonnet-5-5', job: null, repos: ['core'], branch: 'tm/T1', base: 'main', worktree: '/wt/core-T1', worktrees: { core: '/wt/core-T1' }, token: 'k1', ...extra })

const DECISION = { id: 'D1', question: 'Which store?', option: 'sqlite', label: 'Keep SQLite', note: 'Keep it.\n\nNo server.', stage: 'claim' }

const prompt = async ({ before, during, claimed, action, extra = {}, args = ARGS, after = { next_action: null } }) => {
  const tm = makeTm({
    chosen: [{ ...T1, action }],
    nodes: { T1: before },
    start: { T1: [() => (tm.set('T1', { status: during, next_action: null }), claim(claimed ?? action, extra))] },
  })
  const { work } = await runWave({ args, tm, agents: () => (tm.set('T1', after), 'done') })
  return work[0].prompt
}

const implement = extra => prompt({ before: node('READY', 'implement'), during: 'IMPLEMENTING', action: 'implement', extra, after: { status: 'IMPLEMENTED', next_action: null } })
const fix = extra => prompt({ before: node('REVIEWED', 'fix', { outcome: 'reject' }), during: 'FIXING', action: 'fix', extra, after: { status: 'FIXED', next_action: null } })
const review = (before, extra) => prompt({ before, during: 'REVIEWING', action: 'review', extra, args: { ...ARGS, reviewerTypes: { task: 'r', rereview: 'r', container: 'r' } }, after: { status: 'REVIEWED', next_action: null } })

for (const [role, run] of [['implement', implement], ['fix', fix]]) {
  test(`an ${role} prompt shows the paths a reused worktree holds uncommitted and the decisions the claim carries`, async () => {
    const p = await run({ uncommitted: { core: ['src/a.py', 'src/b.py'] }, decisions: [DECISION] })
    assert.ok(p.includes('\nuncommitted: in core, src/a.py, src/b.py'), p)
    assert.ok(p.includes('\ndecisions:\n- D1 (claim): Which store? Chosen sqlite: Keep SQLite.\n    > Keep it.\n    > \n    > No server.'), p)
  })

  test(`an ${role} prompt of a claim with neither names neither`, async () => {
    const p = await run({})
    assert.ok(!p.includes('uncommitted'), p)
    assert.ok(!p.includes('decisions:'), p)
  })
}

test('a re-review prompt shows the findings answered since the verdict, a first review none', async () => {
  const again = await review(node('FIXED', 'review', { outcome: 'reject' }), { answered_since_verdict: [2, 5] })
  assert.ok(again.includes('\nanswered_since_verdict: 2, 5'), again)
  const first = await review(node('IMPLEMENTED', 'review'), { answered_since_verdict: [2, 5] })
  assert.ok(!first.includes('answered_since_verdict'), first)
})

test('a review prompt shows the findings the owner ruled and the decisions, and never an uncommitted path', async () => {
  const p = await review(node('IMPLEMENTED', 'review'), { ruled: [{ number: 3, ruling: 'dismissed', ruled_by: 'D7' }], decisions: [DECISION], uncommitted: { core: ['x.py'] } })
  assert.ok(p.includes('\nruled: finding 3 dismissed by D7'), p)
  assert.ok(p.includes('\ndecisions:\n- D1 (claim)'), p)
  assert.ok(!p.includes('uncommitted'), p)
})

test('a landing prompt closes with the push form that carries both runs\' failing ids', async () => {
  const stopped = json({ id: 'J1', kind: 'land', node_id: 'T1', repo: 'core', target: 'main', state: 'needs_agent', step: 'gate', worktree: '/est/.worktrees/land-T1', pid: 1, heartbeat: null, result: 'unattributed' })
  const tm = makeTm({
    chosen: [{ ...T1, action: 'merge' }],
    nodes: { T1: node('MERGING', 'merge', { outcome: 'approve' }) },
    start: { T1: [() => claim('merge', { job: 'J1' })] },
    job: { J1: [stopped] },
    parked: ['J1'],
  })
  const { work } = await runWave({ args: ARGS, tm, agents: () => (tm.resume('J1'), 'done') })
  const p = work.find(w => /-agent:/.test(w.opts.label)).prompt
  assert.ok(p.includes('--push --tip-failing <ids> --base-failing <ids>'), p)
})

test('every prompt gives its heartbeat the lease flags, and a wait past ten minutes the detached form', async () => {
  for (const p of [await implement({}), await fix({})]) {
    assert.ok(p.includes('tm task heartbeat T1 --agent wf-s1-T1 --token k1 -- <command>'), p)
    assert.ok(p.includes('tm task heartbeat T1 --agent wf-s1-T1 --token k1 --detach -- <command>'), p)
    assert.ok(p.includes('tm job status <job> --wait <seconds>'), p)
  }
})

test('no prompt names tm check or a finding\'s rule', async () => {
  const prompts = [
    await implement({ decisions: [DECISION], uncommitted: { core: ['a'] } }),
    await fix({}),
    await review(node('IMPLEMENTED', 'review'), {}),
    await review(node('FIXED', 'review', { outcome: 'reject' }), { answered_since_verdict: [1] }),
  ]
  for (const p of prompts) {
    assert.doesNotMatch(p, /tm check\b|--rule\b|\brule:/, p)
    assert.ok(/--agent wf-s1-T1 --token k1/.test(p), p)
  }
})

test('holdMerge is refused before any command runs, naming the decision that holds a landing', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('READY', 'implement') } })
  const asked = []
  const wrapped = { ...tm, reply: cmd => (asked.push(cmd), tm.reply(cmd)) }
  await assert.rejects(
    runWave({ args: { ...ARGS, holdMerge: ['T1'] }, tm: wrapped }),
    e => e.message.startsWith('args.holdMerge is no longer read: ') && e.message.includes('tm decision block <decision-id> --landing --tasks <ids>'),
  )
  assert.deepEqual(asked, [])
})

test('an empty holdMerge is refused as well, so a stale caller is told', async () => {
  await assert.rejects(runWave({ args: { ...ARGS, holdMerge: [] }, tm: makeTm() }), /args\.holdMerge is no longer read/)
})
