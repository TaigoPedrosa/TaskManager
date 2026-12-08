import { test } from 'node:test'
import assert from 'node:assert/strict'

import { json, makeTm, runWave } from './harness.mjs'

const T1 = { id: 'T1', kind: 'task', action: 'review', model: 'claude-sonnet-5-5', repos: ['core'], requires: [], job: null, migration: false }
const node = status => ({ id: 'T1', kind: 'task', status, next_action: status === 'IMPLEMENTED' ? 'review' : null, outcome: null, merge: 'spec' })
const claim = json({ action: 'review', reason: null, model: 'claude-sonnet-5-5', job: null, repos: ['core'], branch: 'tm/T1', base: 'main', worktree: null, worktrees: {}, token: 'k1' })
const ARGS = { session: 's1', root: '/est', reviewerTypes: { task: 'task-reviewer', rereview: 'r', container: 'c' } }

const review = (tmOpts, agents, args = ARGS) => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('IMPLEMENTED') },
    start: { T1: [() => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim)] },
    ...tmOpts,
  })
  return runWave({ args, tm, agents: agents ? p => agents(tm, p) : undefined }).then(r => ({ ...r, tm }))
}

test('without worktreeDir the reviewer worktree path is absolute, joined to the root when the config is relative', async () => {
  const { work } = await review({}, tm => (tm.set('T1', { status: 'REVIEWED' }), 'done'))
  assert.ok(work[0].prompt.includes('/est/worktrees/core-T1-review-k1'), work[0].prompt)
  assert.ok(!work[0].prompt.includes('config get worktree_dir'), work[0].prompt)
})

test('an absolute worktree_dir config is used as it is', async () => {
  const { work } = await review({ worktreeDir: '/var/wt' }, tm => (tm.set('T1', { status: 'REVIEWED' }), 'done'))
  assert.ok(work[0].prompt.includes('/var/wt/core-T1-review-k1'), work[0].prompt)
})

test('a worktreeDir argument is used as given and the config is never read', async () => {
  const { work, ops } = await review({}, tm => (tm.set('T1', { status: 'REVIEWED' }), 'done'), { ...ARGS, worktreeDir: '/wt' })
  assert.ok(work[0].prompt.includes('/wt/core-T1-review-k1'), work[0].prompt)
  assert.ok(!ops.some(c => /config get/.test(c)))
})

test('the reviewer tree is removed after a review that returned nothing', async () => {
  const { tm, result } = await review({}, () => null)
  assert.deepEqual(tm.removed, ['/est/worktrees/core-T1-review-k1'])
  assert.ok(result.results[0].trail.some(t => t.startsWith('released')), JSON.stringify(result))
})

test('the reviewer tree is removed after a review that closed', async () => {
  const { tm } = await review({}, tm => (tm.set('T1', { status: 'REVIEWED' }), 'done'))
  assert.deepEqual(tm.removed, ['/est/worktrees/core-T1-review-k1'])
})

test('a tree that stays on disk is named in the trail', async () => {
  const { result } = await review({ removeExit: 1 }, tm => (tm.set('T1', { status: 'REVIEWED' }), 'done'))
  assert.ok(result.results[0].trail.some(t => t.includes('could not be removed')), JSON.stringify(result))
})

test('a worktree directory that cannot be read releases the step and cuts nothing', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('IMPLEMENTED') }, start: { T1: [() => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim)] } })
  const reply = tm.reply.bind(tm)
  tm.reply = cmd => (/config get worktree_dir/.test(cmd) ? { stdout: '' } : reply(cmd))
  const { work, result } = await runWave({ args: ARGS, tm })
  assert.equal(work.length, 0)
  assert.ok(result.results[0].trail.some(t => t.includes('the worktree directory could not be read')), JSON.stringify(result))
})
