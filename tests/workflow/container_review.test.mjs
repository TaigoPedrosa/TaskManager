import { test } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'

import { json, makeTm, runWave } from './harness.mjs'

const ARGS = { session: 's1', worktreeDir: '/wt', root: '/est' }
const SPEC = { id: 'S1', kind: 'spec', action: 'review', model: 'claude-opus-5-5', repos: ['a'], requires: [], job: null, migration: false }
const claim = json({ action: 'review', reason: null, model: 'claude-opus-5-5', job: null, repos: ['a'], branch: 'tm/S1', base: 'main', bases: { a: 'main' }, remotes: { a: null }, worktree: null, worktrees: {}, token: 'k1' })

const reviewOf = branches => {
  const tm = makeTm({
    chosen: [SPEC],
    nodes: { S1: { id: 'S1', kind: 'spec', status: 'FIXED', next_action: 'review', outcome: null, merge: 'spec', review_cycles: 0 } },
    branches,
    start: { S1: [() => (tm.set('S1', { status: 'REVIEWING', next_action: null }), claim)] },
  })
  const agents = () => (tm.set('S1', { status: 'DONE', next_action: null }), 'done')
  return runWave({ args: ARGS, tm, agents })
}

const git = (dir, ...a) => execFileSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false', ...a], { stdio: 'pipe' }).toString()

// A repository whose only trace of S1 is the merge commit of its child, with the given subject.
const withMerge = subject => {
  const dir = mkdtempSync(`${tmpdir()}/lineage-`)
  git(dir, 'init', '-q', '-b', 'main')
  const commit = (file, message) => (writeFileSync(`${dir}/${file}`, message), git(dir, 'add', file), git(dir, 'commit', '-q', '-m', message))
  commit('base.txt', 'base')
  git(dir, 'checkout', '-q', '-b', 'tm/S1')
  commit('child.txt', 'feat(S1): its change')
  git(dir, 'checkout', '-q', 'main')
  commit('main.txt', 'main moves')
  git(dir, 'merge', '-q', '--no-ff', '-m', subject, 'tm/S1')
  return dir
}

const grepOf = prompt => prompt.match(/git -C \S+ (log -p --diff-merges=first-parent -E --grep '[^']+' HEAD --)/)[1]

test('a container review whose branch exists reads the merge-base diff of its branch in a detached worktree of it', async () => {
  const { work } = await reviewOf({ a: ['tm/S1'] })
  assert.equal(work.length, 1)
  assert.ok(work[0].prompt.includes('worktree add --no-checkout --detach /wt/a-S1-review-k1 tm/S1, '), work[0].prompt)
  assert.ok(work[0].prompt.includes('git -C /wt/a-S1-review-k1 diff main...HEAD'), work[0].prompt)
  assert.ok(!work[0].prompt.includes('--grep'), work[0].prompt)
})

for (const [name, subject] of [
  ['an old merge subject', 'merge(S1): land tm/S1 on main'],
  ['a new merge subject', 'merge(S1): merge tm/S1 into main'],
]) {
  test(`a container review whose branch is absent reads the lineage of ${name}`, async () => {
    const { work } = await reviewOf({ a: [] })
    assert.ok(work[0].prompt.includes('worktree add --no-checkout --detach /wt/a-S1-review-k1 main, '), work[0].prompt)
    assert.ok(work[0].prompt.includes('git -C /wt/a-S1-review-k1 log -p --diff-merges=first-parent'), work[0].prompt)
    const dir = withMerge(subject)
    try {
      const out = execFileSync('sh', ['-c', `git -C ${dir} ${grepOf(work[0].prompt)}`]).toString()
      assert.ok(out.includes(subject), out)
      assert.ok(out.includes('child.txt'), out)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })
}

// A repository whose tm/S1 took main in with a conflict an agent resolved as `both`.
const withResolvedSync = () => {
  const dir = mkdtempSync(`${tmpdir()}/resync-`)
  git(dir, 'init', '-q', '-b', 'main')
  const commit = (file, text, message) => (writeFileSync(`${dir}/${file}`, text), git(dir, 'add', file), git(dir, 'commit', '-q', '-m', message))
  commit('app.txt', 'base\n', 'base')
  git(dir, 'checkout', '-q', '-b', 'tm/S1')
  commit('app.txt', 'branch\n', 'feat(S1): its change')
  git(dir, 'checkout', '-q', 'main')
  commit('app.txt', 'main\n', 'main moves')
  git(dir, 'checkout', '-q', 'tm/S1')
  try { git(dir, 'merge', '-q', '-m', 'merge(S1): sync main into tm/S1', 'main') } catch { /* the conflict the agent resolves */ }
  writeFileSync(`${dir}/app.txt`, 'both\n')
  git(dir, 'add', 'app.txt')
  git(dir, 'commit', '-q', '--no-edit')
  return { dir, sha: git(dir, 'rev-parse', 'HEAD').trim() }
}

for (const status of ['REVIEWED', 'FIXED']) test(`a container review claimed with ranges from ${status} reads only the merge of each resolved sync, its resolution shown`, async () => {
  const { dir, sha } = withResolvedSync()
  try {
    const resynced = json({ ...JSON.parse(claim.text), ranges: { a: [`${sha}^!`] } })
    const tm = makeTm({
      chosen: [SPEC],
      nodes: { S1: { id: 'S1', kind: 'spec', status, next_action: 'review', outcome: 'approve', merge: 'spec', review_cycles: 1 } },
      branches: { a: ['tm/S1'] },
      start: { S1: [() => (tm.set('S1', { status: 'REVIEWING', next_action: null }), resynced)] },
    })
    const agents = () => (tm.set('S1', { status: 'DONE', next_action: null }), 'done')
    const reviewerTypes = { task: 'task-reviewer', rereview: 'rereviewer', container: 'container-reviewer' }
    const { work } = await runWave({ args: { ...ARGS, reviewerTypes }, tm, agents })
    assert.equal(work[0].opts.agentType, 'container-reviewer')
    const prompt = work[0].prompt
    const read = `git -C /wt/a-S1-review-k1 log -p --remerge-diff '${sha}^!'`
    assert.ok(prompt.includes(read), prompt)
    assert.ok(!prompt.includes('diff main...HEAD'), prompt)
    assert.ok(!prompt.includes('judge only the findings'), prompt)
    const out = execFileSync('sh', ['-c', read.replace('/wt/a-S1-review-k1', dir)]).toString()
    assert.ok(out.includes('+both'), out)
    assert.equal(out.match(/^commit /gm).length, 1, out)
    assert.ok(!out.includes('+branch'), out)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
