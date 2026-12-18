import { test } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { SOURCE, TM_VERSION, discovery, djb2, json, landedRepo, makeTm, meta, realCksum, runWave, scriptCksum } from './harness.mjs'

const ARGS = { session: 's1', worktreeDir: '/wt', root: '/est' }
const T1 = { id: 'T1', kind: 'task', action: 'implement', model: 'claude-sonnet-5-5', repos: ['core'], requires: [], job: null, migration: false }

const node = (status, next_action, extra = {}) => ({ id: 'T1', kind: 'task', status, next_action, outcome: null, merge: 'spec', ...extra })
const claim = (action, extra = {}) =>
  json({ action, reason: null, model: 'claude-sonnet-5-5', job: null, repos: ['core'], branch: 'tm/T1', base: 'main', worktree: null, worktrees: {}, token: 'k1', ...extra })
const jobAt = (state, extra = {}) =>
  json({
    id: 'J1', kind: 'merge', node_id: 'T1', repo: 'core', target: 'main', state, step: 'checks',
    worktree: '/est/.worktrees/land-T1', pid: 4242, heartbeat: null, result: null, ...extra,
  })
const starts = ops => ops.filter(c => / task start /.test(c))
const releases = ops => ops.filter(c => / task release /.test(c))
const gets = ops => ops.filter(c => / task get /.test(c))
// The first run id the fake tm mints.
const RUN1 = '00000000000000000000000000000001'
const discoverCmd = ops => ops.find(c => / wave discover /.test(c)).match(/^out=\$\((.*) 2>&1\); rc=/)[1]
// The shell command that frees a failed discovery's reservations; the fake tm answers it as tm does.
const FREES_RUN = /^ids=\$\(tm wave discover --lines .* 2>\/dev\/null \| awk '\$1=="N"\{print \$2\}'\); \[ -z "\$ids" \] \|\| tm wave unreserve --session s1 \$ids >\/dev\/null 2>&1$/
const freeingRun = tm => {
  const reply = tm.reply.bind(tm)
  tm.reply = cmd => (FREES_RUN.test(cmd) ? { stdout: '__EXIT:0\n' } : reply(cmd))
  return tm
}
// A release the script makes without having read a claim can name only the agent.
const releaseCmd = (id, args) => `out=$({ tm task release ${id} ${args} >/dev/null; } 2>&1); rc=$?; printf '%s\\n' "$out"; printf '__CHECK '; printf '%s' "$out" | cksum; exit $rc`
const RELEASE_T1 = releaseCmd('T1', '--agent wf-s1-T1')
const releaseOf = token => releaseCmd('T1', `--agent wf-s1-T1 --token ${token}`)
const REVIEWERS = { task: 'task-reviewer', rereview: 'scoped-re-reviewer', container: 'branch-reviewer' }
const scopeOf = work => work.prompt.split('\n').find(line => line.startsWith('Scope: '))

test('session is required', async () => {
  await assert.rejects(runWave({ args: { worktreeDir: '/wt' }, tm: makeTm() }), /args\.session is required/)
})

test('without worktreeDir a claim leaves the worktree directory to the estate config', async () => {
  const fresh = () => {
    const tm = makeTm({
      chosen: [T1],
      nodes: { T1: node('READY', 'implement') },
      start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/est/.worktrees/core-T1' }))] },
    })
    return tm
  }
  const without = await runWave({ args: { session: 's1', root: '/est' }, tm: fresh() })
  const given = await runWave({ args: ARGS, tm: fresh() })
  assert.ok(starts(without.ops).length > 0)
  for (const c of starts(without.ops)) assert.doesNotMatch(c, /--worktree-dir/)
  for (const c of starts(given.ops)) assert.match(c, /--worktree-dir \/wt /)
})

for (const key of ['release', 'maxFixRounds']) {
  test(`a caller passing ${key} is told what replaced it`, async () => {
    await assert.rejects(runWave({ args: { ...ARGS, [key]: [] }, tm: makeTm() }), new RegExp(`args\\.${key} is no longer read`))
  })
}

test('discovery asks about every spec unless specs names some', async () => {
  const all = await runWave({ args: ARGS, tm: makeTm() })
  const some = await runWave({ args: { ...ARGS, specs: ['S1', 'S2'] }, tm: makeTm() })
  assert.equal(discoverCmd(all.ops), `tm wave discover --lines --reserve ${RUN1} --session s1 --harness claude-code`)
  assert.equal(discoverCmd(some.ops), `tm wave discover --lines --reserve ${RUN1} --spec S1 --spec S2 --session s1 --harness claude-code`)
})

for (const [key, config] of [['slots', 'dispatch.slots'], ['maxStrong', 'dispatch.max_strong']]) {
  test(`a ${key} arg is refused naming its config key`, async () => {
    const made = makeTm()
    const asked = []
    const tm = { ...made, reply: cmd => (asked.push(cmd), made.reply(cmd)) }
    await assert.rejects(
      runWave({ args: { ...ARGS, [key]: 3 }, tm }),
      e => e.message.startsWith(`args.${key} is no longer read: `) && e.message.includes(`run tm config set ${config} <n>`),
    )
    assert.deepEqual(asked, [], key)
  })
}

test('a discovery that exits non-zero logs the first line of its output', async () => {
  const line = '--slots is no longer read: run tm config set dispatch.slots 3'
  let refused = 0
  const tm = makeTm({
    chosen: [T1],
    reshape: (inner, stdout) =>
      /wave discover/.test(inner) && ++refused === 1 ? `${line}\n__CHECK ${realCksum(line)}\n__EXIT:2\n` : stdout,
  })
  const { logs } = await runWave({ args: ARGS, tm })
  assert.ok(logs.some(l => l.includes(line)), logs.join('\n'))
})

test('whenToUse points at the dispatch guide and names no argument or retired width', () => {
  const { whenToUse } = meta()
  assert.ok(whenToUse.includes('tm guide dispatch'), whenToUse)
  for (const word of ['slots', 'maxStrong', '--slots', '--max-strong', 'tick_budget', 'Dispatcher tick']) assert.ok(!whenToUse.includes(word), word)
})

test('discovery reserves at most the run\'s maxBatch', async () => {
  const { ops } = await runWave({ args: { ...ARGS, maxBatch: 3 }, tm: makeTm() })
  assert.equal(discoverCmd(ops), `tm wave discover --lines --reserve ${RUN1} --session s1 --harness claude-code --reserve-limit 3`)
})

test('the plugin version constant equals the version tm ships with', () => {
  assert.equal(SOURCE.match(/const PLUGIN_VERSION = '([^']+)'/)[1], TM_VERSION)
})

test('a tm of another version stops the run before any other command', async () => {
  const tm = makeTm({ chosen: [T1], installedVersion: '0.3.28' })
  const seen = []
  const reply = tm.reply
  tm.reply = cmd => (seen.push(cmd), reply(cmd))
  await assert.rejects(runWave({ args: ARGS, tm }), e => e.message.includes(TM_VERSION) && e.message.includes('0.3.28'))
  assert.equal(seen.length, 1)
  assert.match(seen[0], /tm --version/)
})

test('a version that cannot be read stops the run before any other command', async () => {
  const tm = makeTm({ chosen: [T1], corrupt: inner => /--version/.test(inner) })
  const seen = []
  const reply = tm.reply
  tm.reply = cmd => (seen.push(cmd), reply(cmd))
  await assert.rejects(runWave({ args: ARGS, tm }), /--version could not be read/)
  assert.ok(seen.every(c => /--version/.test(c)))
})

test('a discovery transcript whose cksum never matches claims nothing', async () => {
  const tm = freeingRun(makeTm({ chosen: [T1], corrupt: inner => /wave discover/.test(inner) }))
  await assert.rejects(runWave({ args: ARGS, tm }), /discovery failed three times/)
})

test('a run whose discovery failed three times frees the reservations its discovery took', async () => {
  const tm = freeingRun(makeTm({ chosen: [T1], corrupt: inner => /wave discover/.test(inner) }))
  const seen = []
  const reply = tm.reply
  tm.reply = cmd => (seen.push(cmd), reply(cmd))
  await assert.rejects(runWave({ args: ARGS, tm }), /discovery failed three times/)
  const frees = seen.filter(c => FREES_RUN.test(c))
  assert.equal(frees.length, 1)
  assert.match(frees[0], new RegExp(`--reserve ${RUN1} `))
})

// Runs the discovery command the script sends in a real shell over a stub tm.
const shellDiscover = (cmd, body) => {
  const dir = mkdtempSync(join(tmpdir(), 'held-'))
  try {
    execFileSync('sh', ['-c', `cat > ${dir}/tm <<'STUB'\n#!/bin/sh\n${body}\nSTUB\nchmod +x ${dir}/tm`])
    const out = execFileSync('sh', ['-c', `export PATH=${dir}:$PATH; ( ${cmd} ); echo "__EXIT:$?"`], { encoding: 'utf8', maxBuffer: 1 << 26 })
    return out
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}
const HELD_STUB = `echo 'N T1 implement sonnet task core -'
pad=$(printf 'x%.0s' $(seq 1 60))
i=0
while [ $i -lt 400 ]; do echo "H NODE-$i: waits for $pad"; i=$((i+1)); done
echo 'W 3'`

test('a held list over 25 KB passes the discovery checksum and the run claims its nodes', async () => {
  assert.ok(execFileSync('sh', ['-c', `sh -c '${HELD_STUB.replace(/'/g, `'\\''`)}' | wc -c`], { encoding: 'utf8' }).trim() > 25000)
  const tm = makeTm({ nodes: { T1: node('READY', 'implement') }, start: { T1: [json({ action: 'blocked', reason: 'x', job: null }, 3)] } })
  const reply = tm.reply
  let relayed = 0
  tm.reply = cmd => {
    if (!/^out=\$\(tm wave discover /.test(cmd)) return reply(cmd)
    const stdout = shellDiscover(cmd, HELD_STUB)
    relayed = stdout.length
    return { stdout }
  }
  const { result, logs, errors } = await runWave({ args: ARGS, tm })
  assert.deepEqual(errors, [])
  assert.ok(relayed < 1000, `relayed ${relayed} bytes`)
  assert.ok(logs.some(l => l.startsWith('wave: T1@implement/')), logs.join('\n'))
  assert.deepEqual(result.held, ['400 nodes held; tm wave discover --lines --session s1 lists why'])
  assert.equal(result.waitingForSlot, 3)
})

test('a discovery that exits non-zero over a held list keeps its exit code and its first line', async () => {
  const { calls } = await runWave({ args: ARGS, tm: makeTm() })
  const out = shellDiscover(calls.find(c => c.kind === 'op' && / wave discover /.test(c.cmd)).cmd, 'echo "tm: boom"; echo "H a"; exit 2')
  assert.match(out, /^tm: boom\nH 1 nodes held; /)
  assert.match(out, /__EXIT:2\n$/)
})

const unreserves = ops => ops.filter(c => / wave unreserve /.test(c))
const unreserveOf = (...ids) => `tm wave unreserve --session s1 ${ids.join(' ')} >/dev/null 2>&1`

const discovers = ops => ops.filter(c => / wave discover /.test(c))

test('every discovery attempt of a run reserves under the one run id minted before the first', async () => {
  let attempts = 0
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) }, corrupt: inner => /wave discover/.test(inner) && ++attempts < 3 })
  const { ops, errors } = await runWave({ args: ARGS, tm })
  assert.deepEqual(errors, [])
  assert.equal(ops[1], "od -An -N16 -tx1 /dev/urandom | tr -d ' \\n'; echo")
  assert.equal(discovers(ops).length, 3)
  for (const c of discovers(ops)) assert.match(c, new RegExp(`--reserve ${RUN1} `))
})

test('each run mints its own run id', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const first = await runWave({ args: ARGS, tm })
  const second = await runWave({ args: ARGS, tm })
  assert.match(discoverCmd(first.ops), new RegExp(`--reserve ${RUN1} `))
  assert.match(discoverCmd(second.ops), /--reserve 00000000000000000000000000000002 /)
})

test('a run whose id cannot be read discovers and claims nothing', async () => {
  const lose = (o, cmd) => /urandom/.test(cmd)
  await assert.rejects(runWave({ args: ARGS, tm: makeTm({ chosen: [T1] }), lose }), /no run id could be read/)
})

// A fake of tm's reservations: a discovery first drops its own run's, then skips every other one.
test('a retry after a discovery whose output was lost chooses the same nodes, and the session holds no other reservation', async () => {
  const T2 = { ...T1, id: 'T2' }
  const held = new Map()
  const tm = makeTm({
    nodes: { T1: node('READY', 'implement'), T2: { ...node('READY', 'implement'), id: 'T2' } },
    start: { T1: [json({ action: 'blocked', reason: 'x', job: null }, 3)], T2: [json({ action: 'blocked', reason: 'x', job: null }, 3)] },
    discover: cmd => {
      const run = cmd.match(/--reserve (\S+)/)[1]
      for (const [id, r] of held) if (r === run) held.delete(id)
      const chosen = [T1, T2].filter(n => !held.has(n.id))
      for (const n of chosen) held.set(n.id, run)
      return discovery(chosen)
    },
  })
  let lost = 0
  const { ops, logs, errors } = await runWave({ args: ARGS, tm, lose: (o, cmd) => /wave discover/.test(cmd) && ++lost === 1 })
  assert.deepEqual(errors, [])
  assert.equal(discovers(ops).length, 2)
  assert.ok(logs.includes('wave: T1@implement/claude-sonnet-5-5, T2@implement/claude-sonnet-5-5; 0 waiting for a slot'), logs.join('\n'))
  assert.deepEqual([...held.keys()].sort(), ['T1', 'T2'])
  assert.deepEqual(unreserves(ops), [])
})

test('a discovery attempt that reads cleanly frees nothing before its claims', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('READY', 'implement') }, start: { T1: [json({ action: 'blocked', reason: 'x', job: null }, 3)] } })
  const { ops } = await runWave({ args: ARGS, tm })
  assert.deepEqual(unreserves(ops), [])
})

test('the ids sliced off past maxBatch are freed for the next run before any claim', async () => {
  const T2 = { ...T1, id: 'T2' }
  const T3 = { ...T1, id: 'T3' }
  const tm = makeTm({
    chosen: [T1, T2, T3],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [json({ action: 'blocked', reason: 'x', job: null }, 3)] },
  })
  const { ops, errors } = await runWave({ args: { ...ARGS, maxBatch: 1 }, tm })
  assert.deepEqual(errors, [])
  assert.ok(ops.indexOf(unreserveOf('T2', 'T3')) < ops.findIndex(c => / task (get|start) /.test(c)))
  assert.deepEqual(unreserves(ops), [unreserveOf('T2', 'T3')])
})

for (const [why, nodes, args] of [
  ['its status cannot be read', {}, ARGS],
  ['it turned terminal', { T1: node('FAILED', null) }, ARGS],
  ['it has no next step', { T1: node('IMPLEMENTING', null) }, ARGS],
]) {
  test(`a node whose run returns before its claim because ${why} has its reservation freed`, async () => {
    const tm = makeTm({ chosen: [T1], nodes })
    const { ops, errors } = await runWave({ args, tm })
    assert.deepEqual(errors, [])
    assert.deepEqual(starts(ops), [])
    assert.deepEqual(unreserves(ops), [unreserveOf('T1')])
  })
}

test('a claim whose transcript cannot be read frees the reservation tm task start may never have reached', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [claim('implement', { worktree: '/wt/core-T1' })] },
    corrupt: inner => / task start /.test(inner),
  })
  const { ops } = await runWave({ args: ARGS, tm })
  assert.deepEqual(unreserves(ops), [unreserveOf('T1')])
})

test('a discovery line of an unknown shape claims nothing', async () => {
  const tm = freeingRun(makeTm({ discover: () => 'N T1 implement sonnet task core\nW 0' }))
  await assert.rejects(runWave({ args: ARGS, tm }), /discovery failed three times/)
})

test('discovery lines carry kind, repos and requires through to the claim', async () => {
  const tm = makeTm({ chosen: [{ ...T1, kind: 'plan', repos: ['api', 'web'], requires: ['figma'] }], nodes: { T1: node('DONE', null) } })
  const { logs, errors } = await runWave({ args: ARGS, tm })
  assert.deepEqual(errors, [])
  assert.ok(logs.some(l => l.startsWith('wave: T1@implement/claude-sonnet-5-5')))
})

test('a payload carrying non-ASCII text passes its checksum', async () => {
  const tm = makeTm({ discover: () => discovery([], { held: ['T9: aguardando a decisão D1'] }) })
  const { logs, errors } = await runWave({ args: ARGS, tm })
  assert.deepEqual(errors, [])
  assert.ok(logs.includes('held: T9: aguardando a decisão D1'))
})

test('a READY task takes one step per run: implement, then review, then merge', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: {
      T1: [
        () => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' })),
        () => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review')),
        () => (tm.set('T1', { status: 'MERGING', next_action: null }), claim('merge', { job: 'J1' })),
      ],
    },
    job: { J1: [() => (tm.set('T1', { status: 'DONE' }), jobAt('succeeded', { step: 'complete' }))] },
  })
  const agents = (prompt, opts) => {
    if (opts.label === 'implement:T1') tm.set('T1', { status: 'IMPLEMENTED', next_action: 'review' })
    if (opts.label === 'review:T1') tm.set('T1', { status: 'REVIEWED', next_action: 'merge', outcome: 'approve' })
    return 'done'
  }

  const implementTick = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(implementTick.errors, [])
  assert.equal(implementTick.result.results[0].status, 'IMPLEMENTED')
  assert.deepEqual(implementTick.work.map(w => w.opts.label), ['implement:T1'])
  assert.equal(starts(implementTick.ops).length, 1)
  assert.equal(gets(implementTick.ops).length, 2, 'one read before the claim and one after the step')

  const reviewTick = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(reviewTick.errors, [])
  assert.equal(reviewTick.result.results[0].status, 'REVIEWED')
  assert.deepEqual(reviewTick.work.map(w => w.opts.label), ['review:T1'])
  assert.equal(starts(reviewTick.ops).length, 1)

  const mergeTick = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(mergeTick.errors, [])
  assert.equal(mergeTick.result.results[0].status, 'DONE')
  assert.deepEqual(mergeTick.work, [])
  assert.equal(starts(mergeTick.ops).length, 1)

  assert.deepEqual(releases([...implementTick.ops, ...reviewTick.ops, ...mergeTick.ops]), [])
})

test('read() names exactly the fields it uses, and never sees the rest', async () => {
  // A poisoned row: fields run()/work() do not read, set to values that would misroute the
  // tick if the fake (or the real CLI) leaked them past --fields.
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: { ...node('READY', 'implement'), verdict: 'reject', branch: 'tm/other', jobs: ['poison'] } },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const agents = () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done')
  const { ops, result } = await runWave({ args: ARGS, tm, agents })
  assert.match(gets(ops)[0], /tm task get T1 --json --fields status,next_action,outcome,merge,review_cycles /)
  assert.equal(result.results[0].status, 'IMPLEMENTED')
})

test('every agent runs under a phase the meta declares, across the run each step takes', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: {
      T1: [
        () => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' })),
        () => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review')),
        () => (tm.set('T1', { status: 'FIXING', next_action: null }), claim('fix', { worktree: '/wt/core-T1' })),
        () => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review')),
        () => (tm.set('T1', { status: 'MERGING', next_action: null }), claim('merge', { job: 'J1' })),
        () => (tm.set('T1', { next_action: null }), claim('merge', { job: 'J1', token: 'k2' })),
      ],
    },
    job: {
      J1: [
        () => (tm.set('T1', { next_action: 'merge' }), jobAt('needs_agent', { step: 'build', result: 'conflict' })),
        jobAt('needs_agent', { step: 'build', result: 'conflict' }),
        jobAt('running'),
        () => (tm.set('T1', { status: 'DONE' }), jobAt('succeeded')),
      ],
    },
  })
  let reviews = 0
  const agents = (prompt, opts) => {
    if (opts.label === 'merge-agent:T1') tm.resume('J1')
    if (opts.label === 'implement:T1') tm.set('T1', { status: 'IMPLEMENTED', next_action: 'review' })
    if (opts.label === 'review:T1') {
      reviews += 1
      tm.set('T1', reviews === 1 ? { status: 'REVIEWED', next_action: 'fix', outcome: 'reject' } : { status: 'REVIEWED', next_action: 'merge', outcome: 'approve' })
    }
    if (opts.label === 'fix:T1') tm.set('T1', { status: 'FIXED', next_action: 'review' })
    return 'done'
  }
  const ticks = []
  for (let i = 0; i < 6; i++) ticks.push(await runWave({ args: ARGS, tm, agents }))
  const calls = ticks.flatMap(t => t.calls)
  const work = ticks.flatMap(t => t.work)
  const errors = ticks.flatMap(t => t.errors)
  const titles = meta().phases.map(p => p.title)
  assert.deepEqual(errors, [])
  assert.deepEqual(work.map(w => w.opts.label), ['implement:T1', 'review:T1', 'fix:T1', 'review:T1', 'merge-agent:T1'])
  for (const call of calls) assert.ok(titles.includes(call.opts.phase), `${call.opts.label} runs under ${call.opts.phase}`)
  assert.equal(ticks[4].work.length, 0, 'the run whose job stops for an agent dispatches nobody')
  assert.equal(ticks[4].result.results[0].status, 'MERGING')
  assert.equal(ticks[5].result.results[0].status, 'DONE')
})

for (const [claimed, models, id] of [
  ['gemini-3-pro', undefined, 'gemini-3-pro'],
  ['claude-opus-5-5', undefined, 'claude-opus-5-5'],
  ['haiku', undefined, 'haiku'],
  ['sonnet', undefined, 'sonnet'],
  ['opus', undefined, 'opus'],
  ['sonnet', { sonnet: 'x' }, 'x'],
  ['gemini-3-pro', { 'gemini-3-pro': 'gemini-3-pro-preview' }, 'gemini-3-pro-preview'],
]) {
  test(`a step claimed on ${claimed} runs on ${id} and its brief names it`, async () => {
    const tm = makeTm({
      chosen: [T1],
      nodes: { T1: node('READY', 'implement') },
      start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { model: claimed, worktree: '/wt/core-T1' }))] },
    })
    const agents = () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done')
    const { work, result } = await runWave({ args: { ...ARGS, ...(models ? { models } : {}) }, tm, agents })
    assert.equal(work[0].opts.model, id)
    assert.match(work[0].prompt, new RegExp(`^Model: ${id}$`, 'm'))
    assert.ok(result.results[0].trail.includes(`implement on ${id}: done`))
  })
}

test('every tm task start the workflow builds names the claude-code harness', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const { ops } = await runWave({ args: ARGS, tm })
  assert.ok(starts(ops).length > 0)
  for (const c of starts(ops)) assert.match(c, / --harness claude-code --json/)
})

test('the workflow source holds no dated model id', () => {
  assert.doesNotMatch(SOURCE, /claude-(haiku|sonnet|opus|fable)-\d/)
})

test('an implement brief names the worktree, the branch, its base and the verb that closes it', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const agents = () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done')
  const { work } = await runWave({ args: { ...ARGS, agentTypes: { core: 'python-dev' } }, tm, agents })
  assert.ok(!work[0].prompt.includes('tm note add'), work[0].prompt)
  assert.ok(!work[0].prompt.includes(':report'), work[0].prompt)
  for (const text of ['tm-task: T1', 'tm guide implement', 'Worktree: /wt/core-T1', 'branch tm/T1', 'based on origin/main', 'tm task complete T1 --agent wf-s1-T1 --token k1', 'tm task release T1 --agent wf-s1-T1 --token k1 --blocked', 'tm render T1 --view subagent']) {
    assert.ok(work[0].prompt.includes(text), text)
  }
  assert.equal(work[0].opts.agentType, 'python-dev')
})

const STEPS = {
  implement: { before: node('READY', 'implement'), during: 'IMPLEMENTING', after: 'IMPLEMENTED' },
  fix: { before: node('REVIEWED', 'fix', { outcome: 'reject' }), during: 'FIXING', after: 'FIXED' },
  review: { before: node('IMPLEMENTED', 'review'), during: 'REVIEWING', after: 'REVIEWED' },
  investigate: { before: node('FAILED', 'investigate'), during: 'INVESTIGATING', after: 'FAILED' },
}
for (const [action, { before, during, after }] of Object.entries(STEPS)) {
  test(`the ${action} brief carries the claim's codegraph lines verbatim under its Brief line, and a claim without them changes nothing`, async () => {
    const lines = ['ready /wt/core-T1', 'Store.save reaches api/routes.py held by T2', 'unavailable (codegraph init left no index in /est/core)']
    const brief = async extra => {
      const tm = makeTm({
        chosen: [{ ...T1, action }],
        nodes: { T1: before },
        start: { T1: [() => (tm.set('T1', { status: during, next_action: null }), claim(action, { worktree: '/wt/core-T1', ...extra }))] },
      })
      const agents = () => (tm.set('T1', { status: after, next_action: null }), 'done')
      const { work, errors } = await runWave({ args: ARGS, tm, agents })
      assert.deepEqual(errors, [])
      return work[0].prompt.split('\n')
    }
    const plain = await brief({})
    const carried = await brief({ codegraph: lines })
    const at = plain.findIndex(l => l.startsWith(action === 'review' ? 'Isolation:' : 'Brief: tm render T1'))
    assert.ok(at > 0)
    assert.ok(!plain.some(l => l.includes('codegraph')))
    assert.deepEqual(carried, [...plain.slice(0, at + 1), ...lines.map(l => `codegraph: ${l}`), ...plain.slice(at + 1)])
  })

  test(`the ${action} brief keeps the agent's scratch files in a folder named for its node, step and claim`, async () => {
    const tm = makeTm({
      chosen: [{ ...T1, action }],
      nodes: { T1: before },
      start: { T1: [() => (tm.set('T1', { status: during, next_action: null }), claim(action, { worktree: '/wt/core-T1' }))] },
    })
    const agents = () => (tm.set('T1', { status: after, next_action: null }), 'done')
    const { work } = await runWave({ args: ARGS, tm, agents })
    assert.ok(work[0].prompt.includes(`Scratch files: write every script, log and temporary file under T1-${action}-k1/`), work[0].prompt)
  })
}

test('a step the agent leaves open is released as a counted failure', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const { ops, work, result } = await runWave({ args: ARGS, tm, agents: () => 'I stopped before committing' })
  assert.deepEqual(work.map(w => w.opts.label), ['implement:T1', 'implement-continue:T1'])
  assert.deepEqual(releases(ops), [releaseOf('k1')])
  assert.ok(result.results[0].trail.includes('implement continued on claude-sonnet-5-5: I stopped before committing'))
  assert.ok(result.results[0].trail.includes('released, the implement step was left open'))
})

for (const [action, { before, during, after }] of Object.entries(STEPS)) {
  test(`a ${action} agent that returns with its step open is continued on the same claim, and a continuation that closes it is not released`, async () => {
    const tm = makeTm({
      chosen: [{ ...T1, action }],
      nodes: { T1: before },
      start: { T1: [() => (tm.set('T1', { status: during, next_action: null }), claim(action, { worktree: '/wt/core-T1' }))] },
    })
    let calls = 0
    const agents = () => (++calls === 1 ? 'waiting on the background test run' : (tm.set('T1', { status: after, next_action: null }), 'done'))
    const { ops, work, result } = await runWave({ args: ARGS, tm, agents })
    assert.deepEqual(work.map(w => w.opts.label), [`${action}:T1`, `${action}-continue:T1`])
    assert.equal(work[1].opts.model, work[0].opts.model)
    assert.ok(work[1].prompt.startsWith(work[0].prompt), work[1].prompt)
    assert.ok(work[1].prompt.includes('waiting on the background test run'), work[1].prompt)
    assert.ok(work[1].prompt.includes(action === 'review' ? 'finding list T1 --yaml' : 'task get T1 --yaml'), work[1].prompt)
    if (action === 'review') assert.ok(!work[1].prompt.includes('task get T1'), work[1].prompt)
    assert.deepEqual(releases(ops), [])
    assert.ok(result.results[0].trail.includes(`${action} continued on claude-sonnet-5-5: done`))
  })
}

test('a continuation agent that dies leaves the step released, with its death on the trail', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  let calls = 0
  const { ops, work, result } = await runWave({ args: ARGS, tm, agents: () => (++calls === 1 ? 'waiting on the gate' : null) })
  assert.equal(work.length, 2)
  assert.deepEqual(releases(ops), [releaseOf('k1')])
  assert.ok(result.results[0].trail.includes('implement continued on claude-sonnet-5-5: the agent died'))
})

test('a step whose status cannot be read after its agent returns is released without a continuation', async () => {
  let returned = false
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
    corrupt: inner => returned && / task get /.test(inner),
  })
  const { ops, work, errors, result } = await runWave({ args: ARGS, tm, agents: () => ((returned = true), 'done') })
  assert.deepEqual(errors, [])
  assert.equal(work.length, 1)
  assert.deepEqual(releases(ops), [releaseOf('k1')])
  assert.ok(result.results[0].trail.includes('released, the implement step was left open'), result.results[0].trail)
})

test("a dead agent's step is released", async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const { ops, work, result } = await runWave({ args: ARGS, tm, agents: () => null })
  assert.equal(work.length, 1)
  assert.deepEqual(releases(ops), [releaseOf('k1')])
  assert.ok(result.results[0].trail.includes('implement on claude-sonnet-5-5: the agent died'))
})

test('a step the agent closed is never released by the script', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const agents = () => (tm.set('T1', { status: 'READY', next_action: null }), 'released --blocked on T2')
  const { ops, work } = await runWave({ args: ARGS, tm, agents })
  assert.equal(work.length, 1)
  assert.deepEqual(releases(ops), [])
})

test("a step already claimed by another dispatcher's next claim is not released", async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const agents = () => (tm.set('T1', { status: 'REVIEWING', next_action: null }), 'done')
  const { ops } = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(releases(ops), [])
})

test("a blocked claim ends the loop with tm's reason and dispatches nobody", async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [json({ action: 'blocked', reason: 'waits on the decisão D1', job: null }, 3)] },
  })
  const { result, work } = await runWave({ args: ARGS, tm })
  assert.deepEqual(work, [])
  assert.equal(result.results[0].status, 'blocked')
  assert.ok(result.results[0].trail.includes('blocked: waits on the decisão D1'))
})

test('a claim whose transcription fails its checksum is released and never acted on', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [claim('implement', { worktree: '/wt/core-T1' })] },
    corrupt: inner => / task start-result /.test(inner),
  })
  const { ops, work } = await runWave({ args: ARGS, tm })
  assert.equal(starts(ops).length, 1)
  assert.deepEqual(work, [])
  assert.deepEqual(releases(ops), [RELEASE_T1])
})

test('a claim transcribed with blank lines around its check line is acted on', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
    reshape: (inner, stdout) => (/ task start-result /.test(inner) ? stdout.replace('\n__CHECK', '\n\n__CHECK').replace('\n__EXIT', '\n\n__EXIT') : stdout),
  })
  const agents = () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done')
  const { ops, work, result } = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(releases(ops), [])
  assert.equal(work.length, 1)
  assert.equal(result.results[0].status, 'IMPLEMENTED')
})

test('the wait for a claim\'s result is a long op, so the runner outwaits a slow claim', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const { calls } = await runWave({ args: ARGS, tm, agents: () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done') })
  const launch = calls.find(c => c.kind === 'op' && / task start /.test(c.cmd))
  const result = calls.find(c => c.kind === 'op' && / task start-result /.test(c.cmd))
  assert.ok(!launch.prompt.includes('Bash tool timeout'), launch.prompt)
  assert.ok(result.prompt.includes('Set the Bash tool timeout to 600000 ms'), result.prompt)
})

const RUNNING = { text: 'the claim is still running: /est/.taskmanager/starts/1-T1.json', exit: 4 }
const resultReads = ops => ops.filter(c => / task start-result /.test(c))
const implementing = () => (tm => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' })))
const worktreeLine = prompt => prompt.split('\n').find(l => l.startsWith('Worktree')).split(',')[0]

test('a claim whose start outlasts the runner is waited for and dispatched once its result is written', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { lease: { ...LEASE, claim_ready_at: null, worktree_path: null } }) },
    start: { T1: [RUNNING, RUNNING, () => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const { ops, work, result } = await runWave({ args: ARGS, tm, agents: () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done') })
  assert.equal(starts(ops).length, 1)
  assert.equal(resultReads(ops).length, 3)
  assert.ok(resultReads(ops).every(c => c.includes('task start-result /est/.taskmanager/starts/1-T1.json --wait 540')), resultReads(ops).join('\n'))
  assert.deepEqual(releases(ops), [])
  assert.deepEqual(work.map(w => worktreeLine(w.prompt)), ['Worktree: /wt/core-T1 — branch tm/T1'])
  assert.ok(work[0].prompt.includes('--token k1'), work[0].prompt)
  assert.equal(result.results[0].status, 'IMPLEMENTED')
})

test('a detached start that tm refuses ends with its reason, no release and no agent', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [{ text: 'T1 declares a file another node holds', exit: 1 }] },
  })
  const { ops, work, result } = await runWave({ args: ARGS, tm })
  assert.deepEqual(releases(ops), [])
  assert.deepEqual(work, [])
  assert.deepEqual(result.results[0].trail, ['claim refused: T1 declares a file another node holds'])
})

test('a detached start that tm blocks ends blocked with its reason and no agent', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [json({ action: 'blocked', reason: 'syncing main' }, 3)] },
  })
  const { ops, work, result } = await runWave({ args: ARGS, tm })
  assert.deepEqual(releases(ops), [])
  assert.deepEqual(work, [])
  assert.deepEqual(result.results[0].trail, ['blocked: syncing main'])
})

test('a claim whose start outlasts every wait is left to its lease, neither released nor dispatched', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [RUNNING] },
  })
  const { ops, work, result } = await runWave({ args: ARGS, tm })
  assert.equal(resultReads(ops).length, 8)
  assert.deepEqual(releases(ops), [])
  assert.deepEqual(work, [])
  assert.deepEqual(result.results[0].trail, ['its claim still runs after 8 waits; its result lands in /est/.taskmanager/starts/1-T1.json'])
})

test('a detached start whose process died is released, never dispatched', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { lease: { ...LEASE, claim_ready_at: null, worktree_path: null } }) },
    start: { T1: [{ text: 'the claim\'s process is gone and wrote no result', exit: 5 }] },
  })
  const { ops, work, result } = await runWave({ args: ARGS, tm })
  assert.deepEqual(releases(ops), [releaseOf('k9')])
  assert.ok(ops.some(c => / wave unreserve /.test(c) && c.includes(' T1 ')), ops.join('\n'))
  assert.deepEqual(work, [])
  assert.deepEqual(result.results[0].trail, ['released, its claim process died before writing a result'])
})

test('a detached start whose process died with no lease of this agent releases nothing', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { lease: { ...LEASE, agent_id: 'wf-other-T1' } }) },
    start: { T1: [{ text: 'gone', exit: 5 }] },
  })
  const { ops, work, result } = await runWave({ args: ARGS, tm })
  assert.deepEqual(releases(ops), [])
  assert.deepEqual(work, [])
  assert.deepEqual(result.results[0].trail, ['its claim process died before writing a result; no lease of this agent could be read'])
})

test('a launch tm refuses ends with its reason and starts no wait', async () => {
  const refuse = (inner, stdout) => (/ task start T1 /.test(inner) ? `no such estate\n__CHECK ${realCksum('no such estate')}\n__EXIT:1\n` : stdout)
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('READY', 'implement') }, start: { T1: [implementing()] }, reshape: refuse })
  const { ops, work, result } = await runWave({ args: ARGS, tm })
  assert.deepEqual(resultReads(ops), [])
  assert.deepEqual(releases(ops), [])
  assert.deepEqual(work, [])
  assert.deepEqual(result.results[0].trail, ['claim refused: no such estate'])
})

test('a launch that printed no usable path is read from the lease like an unreadable claim', async () => {
  const spaced = (inner, stdout) => (/ task start T1 /.test(inner) ? `a b\n__CHECK ${realCksum('a b')}\n__EXIT:0\n` : stdout)
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('READY', 'implement', { lease: { ...LEASE, claim_ready_at: null } }) }, start: { T1: [implementing()] }, reshape: spaced })
  const { ops, work, result } = await runWave({ args: ARGS, tm })
  assert.deepEqual(resultReads(ops), [])
  assert.deepEqual(releases(ops), [])
  assert.deepEqual(work, [])
  assert.ok(JSON.stringify(result).includes('its claim could not be read; the lease it holds lapses'), JSON.stringify(result))
})

const LEASE = { agent_id: 'wf-s1-T1', action: 'implement', token: 'k9', route: 'standard', branch_name: 'tm/T1', worktree_path: '/wt/core-T1', claim_ready_at: '2026-12-05T10:00:00+00:00', repos: ['core'], bases: { core: 'main' }, remotes: { core: 'origin' } }
const dropAByte = (inner, stdout) => (/ task start-result /.test(inner) ? stdout.replace('{', '') : stdout)

test('a claim whose output reached the runner one byte short is dispatched from its live lease and never released', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { lease: LEASE }) },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
    reshape: dropAByte,
  })
  const agents = () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done')
  const { ops, work } = await runWave({ args: ARGS, tm, agents })
  assert.equal(starts(ops).length, 1)
  assert.deepEqual(releases(ops), [])
  assert.equal(work.length, 1)
  assert.ok(work[0].prompt.includes('--token k9'), work[0].prompt)
  assert.ok(work[0].prompt.includes('Worktree: /wt/core-T1 — branch tm/T1'), work[0].prompt)
})

for (const action of ['implement', 'fix']) {
  test(action === 'fix' ? 'a fix claim rebuilt from a lease whose claim has not finished is not dispatched and not released' : 'a claim rebuilt from an implement lease whose claim has not finished is not dispatched and not released', async () => {
    const tm = makeTm({
      chosen: [T1],
      nodes: { T1: node('READY', action, { lease: { ...LEASE, action, claim_ready_at: null } }) },
      start: { T1: [() => claim(action, { worktree: '/wt/core-T1' })] },
      reshape: dropAByte,
    })
    const { ops, work, result } = await runWave({ args: ARGS, tm })
    assert.equal(starts(ops).length, 1)
    assert.deepEqual(releases(ops), [])
    assert.deepEqual(work, [])
    assert.ok(JSON.stringify(result).includes('its claim could not be read; the lease it holds lapses unless an agent takes the step over'), JSON.stringify(result))
  })
}

const SPEC_LEASE = { ...LEASE, agent_id: 'wf-s1-S1', token: 'k9', branch_name: 'tm/S1', repos: ['a', 'b'], bases: { a: 'main', b: 'main' }, remotes: { a: null, b: null } }

test('a container review rebuilt from its lease cuts its branch where it exists and the target where it does not', async () => {
  const tm = makeTm({
    chosen: [{ id: 'S1', kind: 'spec', action: 'review', model: 'claude-opus-5-5', repos: ['a', 'b'], requires: [], job: null, migration: false }],
    nodes: { S1: { ...node('IMPLEMENTED', 'review'), id: 'S1', kind: 'spec', lease: { ...SPEC_LEASE, action: 'review', worktree_path: null, worktrees: {} } } },
    branches: { a: ['tm/S1'] },
    start: { S1: [() => (tm.set('S1', { status: 'REVIEWING', next_action: null }), claim('review', { model: 'claude-opus-5-5', repos: ['a', 'b'], branch: 'tm/S1', base: 'main' }))] },
    reshape: dropAByte,
  })
  const { work } = await runWave({ args: ARGS, tm, agents: closesOn(tm) })
  assert.ok(work[0].prompt.includes('worktree add --no-checkout --detach /wt/a-S1-review-k9 tm/S1, '), work[0].prompt)
  assert.ok(work[0].prompt.includes('git -C /wt/a-S1-review-k9 diff main...HEAD'), work[0].prompt)
  assert.ok(work[1].prompt.includes('worktree add --no-checkout --detach /wt/b-S1-review-k9 main, '), work[1].prompt)
  assert.ok(work[1].prompt.includes('git -C /wt/b-S1-review-k9 log -p --diff-merges=first-parent'), work[1].prompt)
})

test('a resync review rebuilt from its lease reads only the resolved merges', async () => {
  const tm = makeTm({
    chosen: [{ id: 'S1', kind: 'spec', action: 'review', model: 'claude-opus-5-5', repos: ['a'], requires: [], job: null, migration: false }],
    nodes: { S1: { ...node('REVIEWED', 'review', { outcome: 'approve', review_cycles: 1 }), id: 'S1', kind: 'spec', lease: { ...SPEC_LEASE, action: 'review', worktree_path: null, worktrees: {}, repos: ['a'], ranges: { a: ['abc123^!'] } } } },
    branches: { a: ['tm/S1'] },
    start: { S1: [() => (tm.set('S1', { status: 'REVIEWING', next_action: null }), claim('review', { model: 'claude-opus-5-5', repos: ['a'], branch: 'tm/S1', base: 'main', ranges: { a: ['abc123^!'] } }))] },
    reshape: dropAByte,
  })
  const { work } = await runWave({ args: ARGS, tm, agents: closesOn(tm) })
  assert.equal(work.length, 1)
  assert.ok(work[0].prompt.includes("git -C /wt/a-S1-review-k9 log -p --remerge-diff 'abc123^!'"), work[0].prompt)
  assert.ok(!work[0].prompt.includes('diff main...HEAD'), work[0].prompt)
})

test('a container fix rebuilt from its lease names the worktree of each repository', async () => {
  const tm = makeTm({
    chosen: [{ id: 'S1', kind: 'spec', action: 'fix', model: 'claude-opus-5-5', repos: ['a', 'b'], requires: [], job: null, migration: false }],
    nodes: { S1: { ...node('REVIEWED', 'fix', { outcome: 'reject' }), id: 'S1', kind: 'spec', lease: { ...SPEC_LEASE, action: 'fix', worktree_path: '/wt/S1', worktrees: { a: '/wt/S1/a', b: '/wt/S1/b' } } }},
    start: { S1: [() => (tm.set('S1', { status: 'FIXING', next_action: null }), claim('fix', { repos: ['a', 'b'], branch: 'tm/S1', worktree: '/wt/S1', worktrees: { a: '/wt/S1/a', b: '/wt/S1/b' } }))] },
    reshape: dropAByte,
  })
  const { work } = await runWave({ args: ARGS, tm, agents: () => (tm.set('S1', { status: 'FIXED', next_action: null }), 'done') })
  assert.ok(work[0].prompt.includes('a at /wt/S1/a'), work[0].prompt)
  assert.ok(work[0].prompt.includes('b at /wt/S1/b'), work[0].prompt)
})

test('a claim whose output was unreadable and whose node holds no lease of this agent is released and not dispatched', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { lease: { ...LEASE, agent_id: 'wf-other-T1' } }) },
    start: { T1: [claim('implement', { worktree: '/wt/core-T1' })] },
    reshape: dropAByte,
  })
  const { ops, work } = await runWave({ args: ARGS, tm })
  assert.deepEqual(work, [])
  assert.deepEqual(releases(ops), [RELEASE_T1])
})

test("the script's cksum agrees with the stock cksum binary", () => {
  for (const text of ['', 'aguardando a decisão D1 — não é assim', 'x'.repeat(70_000)]) {
    assert.equal(scriptCksum(text), realCksum(text))
  }
})

test('a check line shaped like a djb2 rather than a cksum is rejected', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [claim('implement', { worktree: '/wt/core-T1' })] },
    corrupt: (inner, text) => (/ task start-result /.test(inner) ? `${djb2(text)} ${text.length}` : false),
  })
  const { ops, work } = await runWave({ args: ARGS, tm })
  assert.equal(starts(ops).length, 1)
  assert.deepEqual(work, [])
  assert.deepEqual(releases(ops), [RELEASE_T1])
})

test('a check line hashed over a payload one byte off is rejected', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [claim('implement', { worktree: '/wt/core-T1' })] },
    corrupt: (inner, text) => (/ task start-result /.test(inner) ? realCksum(`${text} `) : false),
  })
  const { ops, work } = await runWave({ args: ARGS, tm })
  assert.equal(starts(ops).length, 1)
  assert.deepEqual(work, [])
  assert.deepEqual(releases(ops), [RELEASE_T1])
})

test('a claim that exits 0 but prints no readable step is released, not left to its lease', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [{ text: 'Warning: config key deprecated\naction: implement', exit: 0 }] },
  })
  const { ops, work, result } = await runWave({ args: ARGS, tm })
  assert.deepEqual(work, [])
  assert.deepEqual(releases(ops), [RELEASE_T1])
  assert.ok(result.results[0].trail.some(t => t.startsWith('released, its claim printed no step')))
})

const STALE = 'state.db is schema 3; run `tm db migrate`, which copies it to state.db.bak and then migrates it to schema 4 keeping every lease, then run this command again'
const unreadableClaim = extra => makeTm({
  chosen: [T1],
  nodes: { T1: node('READY', 'implement') },
  start: { T1: [{ text: 'action: implement', exit: 0 }] },
  ...extra,
})
const releasedTrail = result => result.results[0].trail.find(t => t.startsWith('released, its claim printed no step'))

test('a release tm refuses leaves the last line of its stderr on the trail, and only that line', async () => {
  const tm = unreadableClaim({ releaseExit: 1, releaseErr: `Traceback noise\nmore noise\n${STALE}` })
  const { result } = await runWave({ args: ARGS, tm })
  assert.equal(releasedTrail(result), `released, its claim printed no step: action: implement (tm refused the release: ${STALE})`)
})

test('a release whose runner output cannot be read says the runner failed', async () => {
  const tm = unreadableClaim({ corrupt: inner => / task release /.test(inner) })
  const { result } = await runWave({ args: ARGS, tm })
  assert.equal(releasedTrail(result), 'released, its claim printed no step: action: implement (the runner failed; tm run sweep returns the step once its lease expires)')
})

test('a release tm accepts leaves no note on the trail', async () => {
  const { result } = await runWave({ args: ARGS, tm: unreadableClaim({}) })
  assert.equal(releasedTrail(result), 'released, its claim printed no step: action: implement')
})

test('a release that exits 1 without printing says so by its exit', async () => {
  const { result } = await runWave({ args: ARGS, tm: unreadableClaim({ releaseExit: 1 }) })
  assert.equal(releasedTrail(result), 'released, its claim printed no step: action: implement (tm refused the release: exit 1)')
})

test('a node at FAILED is not claimed', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const { ops, result } = await runWave({ args: ARGS, tm })
  assert.deepEqual(starts(ops), [])
  assert.equal(result.results[0].status, 'FAILED')
})

const investigating = () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'investigate' }],
    nodes: { T1: node('FAILED', 'investigate') },
    start: { T1: [() => (tm.set('T1', { status: 'INVESTIGATING', next_action: null }), claim('investigate'))] },
  })
  return tm
}

test('a FAILED node owing an investigation is claimed and its agent is told to read the investigate guide and close with tm task complete', async () => {
  const tm = investigating()
  const agents = () => (tm.set('T1', { status: 'FAILED', next_action: null }), 'done')
  const { ops, work, errors } = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(errors, [])
  assert.equal(starts(ops).length, 1)
  assert.deepEqual(work.map(w => [w.opts.label, w.opts.phase]), [['investigate:T1', 'Investigate']])
  for (const text of ['tm guide investigate', 'tm task complete T1 --agent wf-s1-T1 --token k1', 'tm task release T1 --agent wf-s1-T1 --token k1 --blocked']) {
    assert.ok(work[0].prompt.includes(text), text)
  }
})

test('an investigate agent is given no worktree line', async () => {
  const tm = investigating()
  const agents = () => (tm.set('T1', { status: 'FAILED', next_action: null }), 'done')
  const { work } = await runWave({ args: ARGS, tm, agents })
  assert.ok(!/Worktree/i.test(work[0].prompt), work[0].prompt)
})

test('a landing its own claim started is handed to an agent only by a later claim', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'merge' }],
    nodes: { T1: node('REVIEWED', 'merge', { outcome: 'approve' }) },
    start: {
      T1: [
        () => (tm.set('T1', { status: 'MERGING', next_action: null }), claim('merge', { job: 'J1' })),
        () => (tm.set('T1', { next_action: null }), claim('merge', { job: 'J1', token: 'k2' })),
      ],
    },
    job: {
      J1: [
        () => (tm.set('T1', { next_action: 'merge' }), jobAt('needs_agent', { step: 'build', result: 'conflict in src/a.py' })),
        jobAt('needs_agent', { step: 'build', result: 'conflict in src/a.py' }),
        jobAt('running'),
        () => (tm.set('T1', { status: 'DONE' }), jobAt('succeeded')),
      ],
    },
  })
  const agents = (prompt, opts) => (opts.label === 'merge-agent:T1' && tm.resume('J1'), 'resolved and resumed')

  const waitTick = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(waitTick.errors, [])
  assert.deepEqual(waitTick.work, [])
  assert.ok(waitTick.result.results[0].trail.includes('merge stopped for an agent; the next claim hands it over'))
  assert.deepEqual(releases(waitTick.ops), [])

  const handoverTick = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(handoverTick.errors, [])
  assert.equal(handoverTick.work.length, 1)
  assert.equal(handoverTick.work[0].opts.label, 'merge-agent:T1')
  assert.equal(handoverTick.work[0].opts.model, 'claude-sonnet-5-5')
  for (const text of ['tm guide merge', 'Job: J1', 'stopped at build', 'Worktree: /est/.worktrees/land-T1', 'tm job status J1 prints what stopped it', 'tm job resume J1 --agent wf-s1-T1 --token k2', '--own-defect']) {
    assert.ok(handoverTick.work[0].prompt.includes(text), text)
  }
  assert.ok(
    !handoverTick.work[0].prompt.includes('conflict in src/a.py'),
    'the job result is not read for this prompt, and the merge agent reads it itself with tm job status',
  )
  assert.equal(handoverTick.result.results[0].status, 'DONE')
  assert.deepEqual(releases(handoverTick.ops), [])
})

test('a landing the handed agent left stopped is released under its claim and counted', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'merge' }],
    nodes: { T1: node('MERGING', 'merge') },
    start: { T1: [() => (tm.set('T1', { next_action: null }), claim('merge', { job: 'J1', token: 'k2' }))] },
    job: { J1: [jobAt('needs_agent', { step: 'push', result: 'push_failed' })] },
  })
  const { ops, result } = await runWave({ args: ARGS, tm })
  assert.deepEqual(releases(ops), [releaseOf('k2')])
  assert.ok(result.results[0].trail.includes('released, the merge agent left the job stopped'))
})

test('a landing that stops again after the agent resumed it is left parked, not released, for the next claim', async () => {
  const again = { step: 'checks', result: { reason: 'unattributed', resumed: 1 } }
  const tm = makeTm({
    chosen: [{ ...T1, action: 'merge' }],
    nodes: { T1: node('MERGING', 'merge') },
    parked: ['J1'],
    start: {
      T1: [
        () => (tm.set('T1', { next_action: null }), claim('merge', { job: 'J1', token: 'k2' })),
        () => (tm.set('T1', { next_action: null }), claim('merge', { job: 'J1', token: 'k3' })),
      ],
    },
    job: {
      J1: [
        jobAt('needs_agent', { step: 'build', result: { reason: 'conflict' } }),
        () => (tm.set('T1', { next_action: 'merge' }), jobAt('needs_agent', again)),
        jobAt('needs_agent', again),
        () => (tm.set('T1', { status: 'DONE' }), jobAt('succeeded')),
      ],
    },
  })
  const agents = (prompt, opts) => (tm.resume('J1'), 'resumed')

  const parkedTick = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(parkedTick.errors, [])
  assert.deepEqual(releases(parkedTick.ops), [])
  assert.equal(starts(parkedTick.ops).length, 1)
  assert.ok(parkedTick.work[0].prompt.includes('--token k2'))

  const completeTick = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(completeTick.errors, [])
  assert.deepEqual(releases(completeTick.ops), [])
  assert.equal(starts(completeTick.ops).length, 1)
  assert.ok(completeTick.work[0].prompt.includes('--token k3'))
  assert.equal(completeTick.result.results[0].status, 'DONE')
})

test("a container's landing follows the next repository's job to the end", async () => {
  const P1 = { id: 'P1', kind: 'plan', action: 'merge', model: 'claude-sonnet-5-5', repos: ['core', 'web'], requires: [], job: null, migration: false }
  const tm = makeTm({
    chosen: [P1],
    nodes: { P1: { ...node('REVIEWED', 'merge', { outcome: 'approve' }), id: 'P1', kind: 'plan' } },
    start: { P1: [() => (tm.set('P1', { status: 'MERGING', next_action: null }), claim('merge', { job: 'J1', repos: ['core', 'web'], branch: 'tm/P1' }))] },
    job: {
      J1: [jobAt('succeeded', { node_id: 'P1', result: { verify: 'ok', next: 'J2' } })],
      J2: [() => (tm.set('P1', { status: 'DONE' }), jobAt('succeeded', { id: 'J2', node_id: 'P1', repo: 'web' }))],
    },
  })
  const { ops, result, errors } = await runWave({ args: ARGS, tm })
  assert.deepEqual(errors, [])
  assert.ok(ops.some(c => / job status J2 --wait 540 /.test(c)))
  assert.equal(result.results[0].status, 'DONE')
})

test('a running job is polled with --wait, under the long runner timeout, until it leaves running', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'merge' }],
    nodes: { T1: node('REVIEWED', 'merge', { outcome: 'approve' }) },
    start: { T1: [() => (tm.set('T1', { status: 'MERGING', next_action: null }), claim('merge', { job: 'J1' }))] },
    job: { J1: [jobAt('running'), jobAt('running'), () => (tm.set('T1', { status: 'DONE' }), jobAt('succeeded'))] },
  })
  const { calls, work } = await runWave({ args: ARGS, tm })
  const waits = calls.filter(c => c.kind === 'op' && / job status J1 --wait 540 --fields \S+ 2>&1\)/.test(c.cmd))
  assert.equal(waits.length, 3)
  for (const w of waits) assert.ok(w.prompt.includes('600000'))
  assert.deepEqual(work, [])
})

const blockedSync = (extra = []) => ({
  T1: [
    json({ action: 'blocked', reason: 'syncing tm/P1', job: 'S1' }, 3),
    ...extra,
  ],
})
const reclaimOf = ops => discovers(ops).filter(c => / --only /.test(c))

test('a node whose sync succeeds is claimed again in the same run and its step runs', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { merge: 'parent' }) },
    start: blockedSync([() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1', base: 'tm/P1' }))]),
    job: { S1: [jobAt('succeeded', { id: 'S1', kind: 'sync' })] },
  })
  const agents = () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done')
  const { ops, work } = await runWave({ args: ARGS, tm, agents })
  assert.equal(starts(ops).length, 2)
  assert.equal(reclaimOf(ops).length, 1)
  assert.deepEqual(work.map(w => w.opts.label), ['implement:T1'])
})

test('a re-claim whose discovery cannot be read frees what it reserved under its fresh run id', async () => {
  const tm = freeingRun(makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { merge: 'parent' }) },
    start: blockedSync(),
    job: { S1: [jobAt('succeeded', { id: 'S1', kind: 'sync' })] },
    corrupt: inner => / --only /.test(inner) && / wave discover /.test(inner),
  }))
  const seen = []
  const reply = tm.reply
  tm.reply = cmd => (seen.push(cmd), reply(cmd))
  const { work } = await runWave({ args: ARGS, tm })
  const frees = seen.filter(c => FREES_RUN.test(c))
  assert.equal(frees.length, 1)
  assert.match(frees[0], /--only T1 /)
  assert.doesNotMatch(frees[0], new RegExp(`--reserve ${RUN1} `))
  assert.deepEqual(work, [])
})

test('a node whose sync succeeds but finds no free slot waits for the next run', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { merge: 'parent' }) },
    start: blockedSync(),
    job: { S1: [jobAt('succeeded', { id: 'S1', kind: 'sync' })] },
    discover: cmd => (/ --only /.test(cmd) ? discovery([], { waiting_for_slot: 1 }) : discovery([T1])),
  })
  const { ops, work } = await runWave({ args: ARGS, tm })
  assert.equal(starts(ops).length, 1)
  assert.equal(reclaimOf(ops).length, 1)
  assert.deepEqual(work, [])
})

test('a sync that stops for an agent is left to the next run', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { merge: 'parent' }) },
    start: blockedSync(),
    job: { S1: [jobAt('needs_agent', { id: 'S1', kind: 'sync', target: 'tm/P1', step: 'build', result: 'conflict' })] },
  })
  const { ops, work } = await runWave({ args: ARGS, tm })
  assert.equal(starts(ops).length, 1)
  assert.equal(reclaimOf(ops).length, 0)
  assert.deepEqual(work, [])
})

test('a node claimed three times in one run is left to the next run', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { merge: 'parent' }) },
    start: { T1: [json({ action: 'blocked', reason: 'syncing tm/P1', job: 'S1' }, 3)] },
    job: { S1: [jobAt('succeeded', { id: 'S1', kind: 'sync' })] },
  })
  const { ops } = await runWave({ args: ARGS, tm })
  assert.equal(starts(ops).length, 3)
  assert.equal(reclaimOf(ops).length, 2)
})

test('the re-claim reserves under a fresh run id', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { merge: 'parent' }) },
    start: blockedSync([() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1', base: 'tm/P1' }))]),
    job: { S1: [jobAt('succeeded', { id: 'S1', kind: 'sync' })] },
  })
  const agents = () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done')
  const { ops } = await runWave({ args: ARGS, tm, agents })
  const [first, again] = discovers(ops)
  assert.match(first, new RegExp(`--reserve ${RUN1} `))
  assert.match(again, /--reserve 00000000000000000000000000000002 .* --reserve-limit 1 --only T1 /)
})

test('a sync stopped for an agent is handed over by a later claim, on the family it names', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { merge: 'parent' }) },
    start: {
      T1: [
        json({ action: 'blocked', reason: 'syncing tm/P1', job: 'S1' }, 3),
        claim('sync', { job: 'S1', base: 'tm/P1' }),
        () => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1', base: 'tm/P1' })),
      ],
    },
    job: {
      S1: [
        jobAt('needs_agent', { id: 'S1', kind: 'sync', target: 'tm/P1', step: 'build', result: 'conflict' }),
        jobAt('needs_agent', { id: 'S1', kind: 'sync', target: 'tm/P1', step: 'build', result: 'conflict' }),
        jobAt('running', { id: 'S1', kind: 'sync' }),
        jobAt('succeeded', { id: 'S1', kind: 'sync' }),
      ],
    },
  })
  const agents = (prompt, opts) => {
    if (opts.label === 'sync-agent:T1') tm.resume('S1')
    if (opts.label === 'implement:T1') tm.set('T1', { status: 'IMPLEMENTED', next_action: null })
    return 'done'
  }

  const waitTick = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(waitTick.work, [])

  const handoverTick = await runWave({ args: { ...ARGS, models: { 'claude-sonnet-5-5': 'aliased' } }, tm, agents })
  assert.deepEqual(handoverTick.errors, [])
  assert.deepEqual(handoverTick.work.map(w => [w.opts.label, w.opts.model]), [['sync-agent:T1', 'aliased']])
  assert.ok(handoverTick.work[0].prompt.includes('tm job resume S1 --agent wf-s1-T1 --token k1'))
  assert.ok(handoverTick.work[0].prompt.includes('under T1-sync-k1/ in your scratchpad directory'))

  const implementTick = await runWave({ args: ARGS, tm, agents })
  assert.deepEqual(implementTick.work.map(w => w.opts.label), ['implement:T1'])

  const allOps = [...waitTick.ops, ...handoverTick.ops, ...implementTick.ops]
  assert.equal(starts(allOps).length, 3)
  assert.deepEqual(releases(allOps), [])
})

test('a sync the handed agent left stopped is released under its claim, so its lease does not hold the node', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    parked: ['S1'],
    start: { T1: [claim('sync', { job: 'S1', base: 'tm/P1', token: 'k2' })] },
    job: { S1: [jobAt('needs_agent', { id: 'S1', kind: 'sync', target: 'tm/P1', step: 'build', result: 'conflict' })] },
  })
  const { ops, result } = await runWave({ args: ARGS, tm, agents: () => 'could not resolve it' })
  assert.deepEqual(releases(ops), [releaseOf('k2')])
  assert.ok(result.results[0].trail.includes('released, the sync agent left the job stopped'))
})

const BRIEF_READERS = /tm render|task render|note list|Brief:|Notes:/
const containerSpec = (repos, extra = {}, { id = 'S1', kind = 'spec', branches } = {}) => {
  const tm = makeTm({
    chosen: [{ id, kind, action: 'review', model: 'claude-opus-5-5', repos, requires: [], job: null, migration: false }],
    nodes: { [id]: { ...node('IMPLEMENTED', 'review'), id, kind } },
    branches,
    start: { [id]: [() => (tm.set(id, { status: 'REVIEWING', next_action: null }), claim('review', { model: 'claude-opus-5-5', repos, branch: `tm/${id}`, base: 'main', ...extra }))] },
  })
  return tm
}
// The seam reviewer, the one prompt that names the closing verb, completes the node.
const closesOn = (tm, id = 'S1') => prompt => {
  if (prompt.includes(`tm task review ${id}`)) tm.set(id, { status: 'DONE', next_action: null })
  return 'done'
}

test('a spec review fans out per repo and the seam reviewer closes', async () => {
  const tm = containerSpec(['a', 'b'])
  const { work, errors } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents: closesOn(tm) })
  assert.deepEqual(errors, [])
  assert.deepEqual(work.map(w => w.opts.label), ['review:S1:a', 'review:S1:b', 'review:S1'])
  assert.deepEqual(work.map(w => w.opts.agentType), ['branch-reviewer', 'branch-reviewer', 'branch-reviewer'])
  const [a, b, seam] = work.map(w => w.prompt)
  for (const prompt of [a, b]) {
    assert.ok(!prompt.includes('tm task review'), prompt)
    assert.ok(!prompt.includes('tm task release'), prompt)
    assert.ok(prompt.includes('You do not close the step'), prompt)
    assert.ok(prompt.includes('tm finding add S1 --agent wf-s1-S1 --token k1'), prompt)
  }
  assert.ok(a.includes('/wt/a-S1-review-k1') && !a.includes('/wt/b-S1-review'), a)
  assert.ok(b.includes('/wt/b-S1-review-k1') && !b.includes('/wt/a-S1-review'), b)
  assert.ok(seam.includes('tm task review S1 --agent wf-s1-S1 --token k1 --approve or --reject'), seam)
  assert.ok(seam.includes('/wt/a-S1-review-seam-k1') && seam.includes('/wt/b-S1-review-seam-k1'), seam)
  assert.ok(!seam.includes('/wt/a-S1-review-k1'), seam)
  assert.ok(seam.includes('tm finding list S1'), seam)
})

test('a spec review whose repository reviewer died runs no seam reviewer and releases the claim naming the repository', async () => {
  const tm = containerSpec(['a', 'b'])
  const { work, ops, result } = await runWave({
    args: { ...ARGS, reviewerTypes: REVIEWERS },
    tm,
    agents: prompt => (prompt.includes('Repository: b') ? null : closesOn(tm)(prompt)),
  })
  assert.deepEqual(work.map(w => w.opts.label), ['review:S1:a', 'review:S1:b'])
  assert.deepEqual(releases(ops), [releaseCmd('S1', '--agent wf-s1-S1 --token k1')])
  assert.ok(result.results[0].trail.some(l => l.startsWith('released, the reviewer of b died')), result.results[0].trail)
})

test('a one-repo spec review runs one reviewer that closes', async () => {
  const tm = containerSpec(['a'])
  const { work } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents: closesOn(tm) })
  assert.equal(work.length, 1)
  assert.ok(work[0].prompt.includes('tm task review S1 --agent wf-s1-S1 --token k1'), work[0].prompt)
})

test('a task review still runs one reviewer', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'review' }],
    nodes: { T1: node('IMPLEMENTED', 'review') },
    start: { T1: [() => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review'))] },
  })
  const { work } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents: () => (tm.set('T1', { status: 'REVIEWED', next_action: null }), 'done') })
  assert.equal(work.length, 1)
  assert.equal(work[0].opts.agentType, 'task-reviewer')
  assert.ok(work[0].prompt.includes('git -C /wt/core-T1-review-k1 diff origin/main...HEAD'), work[0].prompt)
})

test('a review prompt cuts each worktree with --no-checkout and then reset --hard', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'review' }],
    nodes: { T1: node('IMPLEMENTED', 'review') },
    start: { T1: [() => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review'))] },
  })
  const { work } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents: () => (tm.set('T1', { status: 'REVIEWED', next_action: null }), 'done') })
  assert.ok(!/worktree add --detach/.test(work[0].prompt), work[0].prompt)
  assert.ok(work[0].prompt.includes('worktree add --no-checkout --detach /wt/core-T1-review-k1 tm/T1, then git -C /wt/core-T1-review-k1 reset --hard -q'), work[0].prompt)
})

test('no review prompt sends the reviewer to the brief', async () => {
  const prompts = []
  const task = makeTm({
    chosen: [{ ...T1, action: 'review' }],
    nodes: { T1: node('IMPLEMENTED', 'review') },
    start: { T1: [() => (task.set('T1', { status: 'REVIEWING', next_action: null }), claim('review'))] },
  })
  prompts.push(...(await runWave({ args: ARGS, tm: task, agents: () => (task.set('T1', { status: 'REVIEWED', next_action: null }), 'done') })).work)
  const again = makeTm({
    chosen: [{ ...T1, action: 'review' }],
    nodes: { T1: node('FIXED', 'review', { outcome: 'reject' }) },
    start: { T1: [() => (again.set('T1', { status: 'REVIEWING', next_action: null }), claim('review'))] },
  })
  prompts.push(...(await runWave({ args: ARGS, tm: again, agents: () => (again.set('T1', { status: 'REVIEWED', next_action: null }), 'done') })).work)
  const container = containerSpec(['a', 'b'])
  prompts.push(...(await runWave({ args: ARGS, tm: container, agents: closesOn(container) })).work)
  assert.equal(prompts.length, 5)
  for (const { prompt } of prompts) {
    assert.doesNotMatch(prompt, BRIEF_READERS)
    assert.ok(!prompt.includes('Sections:'), prompt)
  }
})

test('a reviewer gets only the repos the claim names', async () => {
  const tm = containerSpec(['a', 'b'], { bases: { a: 'main', b: 'main', c: 'main' }, remotes: { a: null, b: null, c: null } })
  const { work } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents: closesOn(tm) })
  assert.equal(work.length, 3)
  for (const { prompt } of work) assert.doesNotMatch(prompt, /\/c-S1|\/est\/c\b|\bc at\b/, prompt)
})

test('a container review reads its diff where its branch exists, and elsewhere what its children merged straight onto the target', async () => {
  const tm = containerSpec(['a', 'b'], {}, { id: 'S2', kind: 'spec', branches: { a: ['tm/S2'] } })
  const { work } = await runWave({ args: ARGS, tm, agents: closesOn(tm, 'S2') })
  assert.ok(work[0].prompt.includes('git -C /wt/a-S2-review-k1 diff origin/main...HEAD'), work[0].prompt)
  assert.ok(!work[0].prompt.includes('--diff-merges'), work[0].prompt)
  assert.ok(scopeOf(work[0]).startsWith('Scope: the whole diff of tm/S2 from its base, in a: '), scopeOf(work[0]))
  assert.ok(work[1].prompt.includes('git -C /wt/b-S2-review-k1 log -p --diff-merges=first-parent'), work[1].prompt)
  assert.ok(scopeOf(work[1]).startsWith('Scope: what the nodes under S2 merged straight onto origin/main, where tm/S2 is absent, in b: '), scopeOf(work[1]))
  const seam = scopeOf(work[2])
  assert.ok(seam.startsWith('Scope: the whole diff of tm/S2 from its base, and what the nodes under S2 merged straight onto origin/main, where tm/S2 is absent, in each repository it touched: '), seam)
})

test('a container review whose branch exists nowhere carries the lineage walk', async () => {
  const tm = containerSpec(['a'], {}, { branches: {} })
  const { work } = await runWave({ args: ARGS, tm, agents: closesOn(tm) })
  assert.ok(work[0].prompt.includes("log -p --diff-merges=first-parent -E --grep '^merge[(](S1)[)]: (land [^ ]+ on|merge [^ ]+ into) main$' HEAD --"), work[0].prompt)
  assert.ok(work[0].prompt.includes('worktree add --no-checkout --detach /wt/a-S1-review-k1 origin/main, '), work[0].prompt)
})

test('a container review whose nodes under it cannot be read is released without a reviewer', async () => {
  const tm = containerSpec(['a'], {}, { branches: {} })
  const { work, ops } = await runWave({ args: ARGS, tm, agents: closesOn(tm), lose: (o, cmd) => / plan list /.test(cmd) })
  assert.deepEqual(work, [])
  assert.equal(releases(ops).length, 1)
})

test('a container review whose branch could not be looked for is released without a reviewer', async () => {
  const tm = containerSpec(['a', 'b'])
  const { work, ops, result } = await runWave({ args: ARGS, tm, agents: closesOn(tm), lose: (o, cmd) => / rev-parse --verify /.test(cmd) })
  assert.deepEqual(work, [])
  assert.equal(releases(ops).length, 1)
  assert.ok(result.results[0].trail.includes('released, the repositories holding tm/S1 could not be read'), result.results[0].trail)
})

test('a task review looks for no branch and walks no lineage', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'review' }],
    nodes: { T1: node('IMPLEMENTED', 'review') },
    start: { T1: [() => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review'))] },
  })
  const { ops } = await runWave({ args: ARGS, tm, agents: () => (tm.set('T1', { status: 'REVIEWED', next_action: null }), 'done') })
  assert.ok(!ops.some(c => / rev-parse --verify | plan list | task list /.test(c)), ops.join('\n'))
})

test("a review reads the spec's target on each repository's own remote, and locally where it has none", async () => {
  const tm = containerSpec(['core', 'web'], { bases: { core: 'trunk', web: 'main' }, remotes: { core: null, web: 'upstream' } }, { branches: {} })
  const { work } = await runWave({ args: ARGS, tm, agents: closesOn(tm) })
  const seam = work.at(-1).prompt
  assert.ok(seam.includes('core at /wt/core-S1-review-seam-k1, cut with git -C /est/core worktree add --no-checkout --detach /wt/core-S1-review-seam-k1 trunk, then git -C /wt/core-S1-review-seam-k1 reset --hard -q'), seam)
  assert.ok(seam.includes('web at /wt/web-S1-review-seam-k1, cut with git -C /est/web worktree add --no-checkout --detach /wt/web-S1-review-seam-k1 upstream/main, then git -C /wt/web-S1-review-seam-k1 reset --hard -q'), seam)
})

// The reviewer's worktree is cut at the target, so HEAD there is the target; the test reads the same
// range in the fixture repository, whose HEAD is its main.
const landingCommand = (prompt, root, repo) => {
  const [command] = prompt.match(/git -C \S+ log [^']*'[^']*' HEAD --/) || []
  assert.ok(command, prompt)
  return command.replace(/-C \S+/, `-C ${root}/${repo}`)
}
const filesOf = command => [...execFileSync('sh', ['-c', command], { encoding: 'utf8' }).matchAll(/^diff --git a\/(\S+)/gm)].map(m => m[1]).sort()

// T9 lands on main beside every container and is no node under it.
const PLAN_CHILDREN = { 'task list --plan P1': ['C1', 'C2'] }
const MERGED_UNDER = [
  { name: 'children that merged onto main', id: 'P1', kind: 'plan', lists: PLAN_CHILDREN, landings: ['C1', 'T9', 'C2'], files: ['C1.txt', 'C2.txt'] },
  { name: 'nothing under it merged', id: 'P1', kind: 'plan', lists: PLAN_CHILDREN, landings: ['T9'], files: [] },
  {
    name: 'a plan and a task under it that merged onto main', id: 'S2', kind: 'spec',
    lists: { 'plan list --spec S2': ['PL1'], 'task list --spec S2': ['C1', 'C3'] }, landings: ['PL1', 'T9', 'C3'], files: ['C3.txt', 'PL1.txt'],
  },
]

for (const target of ['origin/main', 'tm/S1']) {
  for (const { name, id, kind, lists, landings, inner, files } of MERGED_UNDER) {
    test(`a ${kind}'s review on ${target} with no branch of its own and ${name} names only revisions there, and reads every merge under it`, async t => {
      const root = mkdtempSync(join(tmpdir(), 'wave-'))
      t.after(() => rmSync(root, { recursive: true, force: true }))
      const onto = target === 'origin/main' ? 'main' : target
      const repos = ['core', 'web']
      for (const repo of repos) landedRepo(join(root, repo), { id, landings, inner, onto })
      const tm = makeTm({
        chosen: [{ id, kind, action: 'review', model: 'claude-opus-5-5', repos, requires: [], job: null, migration: false }],
        nodes: { [id]: { ...node('IMPLEMENTED', 'review', { merge: target === 'tm/S1' ? 'parent' : 'spec' }), id, kind } },
        lists,
        start: { [id]: [() => (tm.set(id, { status: 'REVIEWING', next_action: null }), claim('review', { model: 'claude-opus-5-5', repos, branch: `tm/${id}`, base: onto }))] },
      })
      const agents = () => (tm.set(id, { status: 'REVIEWED', next_action: null }), 'done')
      const { work, errors } = await runWave({ args: { ...ARGS, root, reviewerTypes: REVIEWERS }, tm, agents })
      assert.deepEqual(errors, [])
      assert.equal(work[0].opts.agentType, 'branch-reviewer')
      assert.ok(scopeOf(work[0]).includes('container review'), scopeOf(work[0]))
      // git exits non-zero on a revision the repository does not hold, and execFileSync throws on it.
      repos.forEach((repo, i) => assert.deepEqual(filesOf(landingCommand(work[i].prompt, root, repo)), files, work[i].prompt))
    })
  }
}

test("a plan's review on origin/release/1.0 reads only the merges that name release/1.0, a dot matching only a dot", async t => {
  const root = mkdtempSync(join(tmpdir(), 'wave-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  landedRepo(join(root, 'core'), {
    id: 'P1', landings: ['C1', 'C2', 'C3'], onto: 'release/1.0', elsewhere: { C2: 'releaseX1.0', C3: 'release/1X0' },
  })
  const tm = makeTm({
    chosen: [{ id: 'P1', kind: 'plan', action: 'review', model: 'claude-opus-5-5', repos: ['core'], requires: [], job: null, migration: false }],
    nodes: { P1: { ...node('IMPLEMENTED', 'review'), id: 'P1', kind: 'plan' } },
    lists: { 'task list --plan P1': ['C1', 'C2', 'C3'] },
    start: { P1: [() => (tm.set('P1', { status: 'REVIEWING', next_action: null }), claim('review', { model: 'claude-opus-5-5', branch: 'tm/P1', base: 'release/1.0' }))] },
  })
  const agents = () => (tm.set('P1', { status: 'REVIEWED', next_action: null }), 'done')
  const { work, errors } = await runWave({ args: { ...ARGS, root, reviewerTypes: REVIEWERS }, tm, agents })
  assert.deepEqual(errors, [])
  const scope = scopeOf(work[0])
  assert.ok(scope.startsWith('Scope: what the nodes under P1 merged straight onto origin/release/1.0, where tm/P1 is absent, '), scope)
  assert.deepEqual(filesOf(landingCommand(work[0].prompt, root, 'core')), ['C1.txt'])
})

test("a plan's review reads each repository's merges on that repository's own target", async t => {
  const root = mkdtempSync(join(tmpdir(), 'wave-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  landedRepo(join(root, 'core'), { id: 'P1', landings: ['C1'], onto: 'trunk' })
  landedRepo(join(root, 'web'), { id: 'P1', landings: ['C1', 'C2'] })
  const tm = makeTm({
    chosen: [{ id: 'P1', kind: 'plan', action: 'review', model: 'claude-opus-5-5', repos: ['core', 'web'], requires: [], job: null, migration: false }],
    nodes: { P1: { ...node('IMPLEMENTED', 'review'), id: 'P1', kind: 'plan' } },
    lists: { 'task list --plan P1': ['C1', 'C2'] },
    start: { P1: [() => (tm.set('P1', { status: 'REVIEWING', next_action: null }), claim('review', { model: 'claude-opus-5-5', repos: ['core', 'web'], branch: 'tm/P1', base: 'trunk', bases: { core: 'trunk', web: 'main' } }))] },
  })
  const agents = () => (tm.set('P1', { status: 'REVIEWED', next_action: null }), 'done')
  const { work, errors } = await runWave({ args: { ...ARGS, root, reviewerTypes: REVIEWERS }, tm, agents })
  assert.deepEqual(errors, [])
  assert.ok(work[0].prompt.includes('merged straight onto origin/trunk,') && work[1].prompt.includes('merged straight onto origin/main,'), work[0].prompt)
  assert.deepEqual(filesOf(landingCommand(work[0].prompt, root, 'core')), ['C1.txt'])
  assert.deepEqual(filesOf(landingCommand(work[1].prompt, root, 'web')), ['C1.txt', 'C2.txt'])
})

test("a spec's review reads the merges of a plan nested under its plan, and of the tasks under that", async () => {
  const tm = makeTm({
    chosen: [{ id: 'S2', kind: 'spec', action: 'review', model: 'claude-opus-5-5', repos: ['core'], requires: [], job: null, migration: false }],
    nodes: { S2: { ...node('IMPLEMENTED', 'review'), id: 'S2', kind: 'spec' } },
    branches: {},
    lists: { 'plan list --spec S2': ['P1'], 'plan list --spec P1': ['P2'], 'task list --plan P1': ['C1'], 'task list --plan P2': ['C2'] },
    start: { S2: [() => (tm.set('S2', { status: 'REVIEWING', next_action: null }), claim('review', { model: 'claude-opus-5-5', branch: 'tm/S2', base: 'main' }))] },
  })
  const agents = () => (tm.set('S2', { status: 'REVIEWED', next_action: null }), 'done')
  const { work, errors } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents })
  assert.deepEqual(errors, [])
  assert.ok(scopeOf(work[0]).includes('^merge[(](S2|P1|P2|C1|C2)[)]: (land [^ ]+ on|merge [^ ]+ into) '), scopeOf(work[0]))
})

test("a plan's review reads a nested plan's own merge and its tasks", async () => {
  const tm = makeTm({
    chosen: [{ id: 'P1', kind: 'plan', action: 'review', model: 'claude-opus-5-5', repos: ['core'], requires: [], job: null, migration: false }],
    nodes: { P1: { ...node('IMPLEMENTED', 'review'), id: 'P1', kind: 'plan' } },
    branches: {},
    lists: { 'plan list --spec P1': ['P2'], 'task list --plan P1': ['C1'], 'task list --plan P2': ['C2'] },
    start: { P1: [() => (tm.set('P1', { status: 'REVIEWING', next_action: null }), claim('review', { model: 'claude-opus-5-5', branch: 'tm/P1', base: 'main' }))] },
  })
  const agents = () => (tm.set('P1', { status: 'REVIEWED', next_action: null }), 'done')
  const { work } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents })
  assert.ok(scopeOf(work[0]).includes('^merge[(](P1|P2|C1|C2)[)]: (land [^ ]+ on|merge [^ ]+ into) '), scopeOf(work[0]))
})

for (const [kind, id] of [['task', 'T1'], ['plan', 'P1']]) {
  test(`a sensitive ${kind}'s review after a fix is scoped to its open findings, on the re-reviewer`, async () => {
    const repos = kind === 'task' ? ['core'] : ['core', 'web']
    const tm = makeTm({
      chosen: [{ ...T1, id, kind, action: 'review', repos }],
      nodes: { [id]: node('FIXED', 'review', { id, kind, outcome: 'reject', review_cycles: 1 }) },
      start: { [id]: [() => (tm.set(id, { status: 'REVIEWING', next_action: null }), claim('review', { repos, branch: `tm/${id}` }))] },
    })
    const agents = () => (tm.set(id, { status: 'REVIEWED', next_action: null }), 'done')
    const { work } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents })
    assert.equal(work[0].opts.agentType, 'scoped-re-reviewer')
    const scope = scopeOf(work[0])
    assert.ok(scope.includes(`tm finding list ${id}`), scope)
    assert.ok(scope.includes(`tm finding reopen ${id} <n> --agent wf-s1-${id} --token k1`), scope)
    for (const r of repos) assert.ok(scope.includes(`git -C /wt/${r}-${id}-review-k1 diff origin/main...HEAD`), scope)
    assert.doesNotMatch(work[0].prompt, BRIEF_READERS)
    assert.ok(!work[0].prompt.includes('container review'))
    assert.ok(work[0].prompt.includes(`tm task review ${id} --agent wf-s1-${id} --token k1 --approve or --reject`))
    assert.ok(work[0].prompt.includes('git worktree remove'))
    assert.ok(work[0].prompt.includes(`/wt/core-${id}-review-k1`))
  })
}

test("a container's first review, claimed from its merge's fix, gets the first-review prompt", async () => {
  const repos = ['core', 'web']
  const tm = makeTm({
    chosen: [{ ...T1, id: 'P1', kind: 'plan', action: 'review', repos }],
    nodes: { P1: node('FIXED', 'review', { id: 'P1', kind: 'plan', outcome: 'merge_failed', review_cycles: 0 }) },
    start: { P1: [() => (tm.set('P1', { status: 'REVIEWING', next_action: null }), claim('review', { repos, branch: 'tm/P1' }))] },
  })
  const { work } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents: closesOn(tm, 'P1') })
  assert.deepEqual(work.map(w => w.opts.agentType), ['branch-reviewer', 'branch-reviewer', 'branch-reviewer'])
  for (const { prompt } of work) {
    assert.ok(prompt.includes('tm finding add P1 --agent wf-s1-P1 --token k1'), prompt)
    assert.ok(!prompt.includes('Record no finding of your own'), prompt)
  }
  assert.ok(work[2].prompt.includes('until you recorded a finding with tm finding add since the claim'), work[2].prompt)
})

test('a container fix across repositories names the worktree tm cut in each', async () => {
  const P1 = { id: 'P1', kind: 'plan', action: 'fix', model: 'claude-opus-5-5', repos: ['core', 'web'], requires: [], job: null, migration: false }
  const worktrees = { core: '/wt/core-P1', web: '/wt/web-P1' }
  const tm = makeTm({
    chosen: [P1],
    nodes: { P1: { ...node('REVIEWED', 'fix', { outcome: 'reject' }), id: 'P1', kind: 'plan' } },
    start: { P1: [() => (tm.set('P1', { status: 'FIXING', next_action: null }), claim('fix', { model: 'claude-opus-5-5', repos: ['core', 'web'], branch: 'tm/P1', worktree: '/wt/P1', worktrees }))] },
  })
  const agents = () => (tm.set('P1', { status: 'FIXED', next_action: null }), 'done')
  const { work } = await runWave({ args: ARGS, tm, agents })
  for (const text of ['core at /wt/core-P1', 'web at /wt/web-P1', 'branch tm/P1', 'tm task complete P1 --agent wf-s1-P1 --token k1']) {
    assert.ok(work[0].prompt.includes(text), text)
  }
  assert.ok(!work[0].prompt.includes('worktree add'))
})

for (const outcome of ['merge_failed', 'reject', 'approve']) {
  test(`a fix answering ${outcome} is pointed at the node's open findings`, async () => {
    const tm = makeTm({
      chosen: [{ ...T1, action: 'fix' }],
      nodes: { T1: node('REVIEWED', 'fix', { outcome }) },
      start: { T1: [() => (tm.set('T1', { status: 'FIXING', next_action: null }), claim('fix', { worktree: '/wt/core-T1' }))] },
    })
    const agents = () => (tm.set('T1', { status: 'FIXED', next_action: null }), 'done')
    const { work } = await runWave({ args: ARGS, tm, agents })
    for (const text of ['tm finding list T1 --open --yaml', 'tm finding close T1 <n> --agent wf-s1-T1 --token k1', 'tm finding dispute T1 <n> --agent wf-s1-T1 --token k1', '--evidence "<what was read or run>"']) {
      assert.ok(work[0].prompt.includes(text), text)
    }
    assert.ok(!work[0].prompt.includes('Sections:'), work[0].prompt)
    assert.ok(!work[0].prompt.includes('tm note add'), work[0].prompt)
    assert.ok(work[0].prompt.includes('tm guide fix'))
    assert.ok(work[0].prompt.includes('only the claim command of its section 1 is done'), work[0].prompt)
    assert.ok(!work[0].prompt.includes('from the step after its claim'), work[0].prompt)
  })
}

for (const [capabilities, expected] of [[{}, undefined], [{ 'python-dev': ['figma'] }, 'python-dev']]) {
  test(`a node requiring figma goes to ${expected ?? 'the default agent'} when python-dev serves ${JSON.stringify(capabilities['python-dev'] ?? [])}`, async () => {
    const tm = makeTm({
      chosen: [{ ...T1, requires: ['figma'] }],
      nodes: { T1: node('READY', 'implement') },
      start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
    })
    const agents = () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done')
    const { work } = await runWave({ args: { ...ARGS, agentTypes: { core: 'python-dev' }, capabilities }, tm, agents })
    assert.equal(work[0].opts.agentType, expected)
    assert.ok(work[0].prompt.includes('Requires: figma'))
  })
}

test('every op runs the tm the caller names', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const { ops } = await runWave({ args: { ...ARGS, tm: '/opt/tm-new/bin/tm' }, tm })
  assert.ok(ops.length >= 3)
  // The run id is the one op that is not a tm command.
  for (const cmd of ops.filter(c => !/urandom/.test(c))) assert.ok(cmd.startsWith('/opt/tm-new/bin/tm ') || cmd.startsWith('out=$(/opt/tm-new/bin/tm '), cmd)
})

// op() names the estate by exporting TM_ROOT ahead of the command it runs, so the runner's own
// cwd never has to agree with args.root: an instruction naming "from <root>" could not be
// satisfied by a runner with a different cwd.
test('every op exports TM_ROOT for the estate instead of naming it in the instructions', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const { calls } = await runWave({ args: ARGS, tm })
  const ops = calls.filter(c => c.kind === 'op')
  assert.ok(ops.length >= 2)
  for (const c of ops) {
    assert.match(c.prompt, /\( export TM_ROOT=\/est; /)
    assert.ok(!c.prompt.includes('from /est,'), c.prompt)
  }
})

test('tm-op runs where it starts, as every runner prompt names no directory and exports TM_ROOT', async () => {
  const runnerDoc = readFileSync(new URL('../../plugin/agents/tm-op.md', import.meta.url), 'utf8')
  assert.ok(runnerDoc.includes('in the directory you start in'), runnerDoc)
  assert.ok(runnerDoc.includes('Do not `cd` first: the command exports `TM_ROOT`'), runnerDoc)
  assert.ok(!runnerDoc.includes('the directory the message names'), runnerDoc)
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const { calls } = await runWave({ args: ARGS, tm })
  const ops = calls.filter(c => c.kind === 'op')
  assert.ok(ops.length >= 2)
  for (const c of ops) {
    assert.match(c.prompt, /^\( export TM_ROOT=\S+; /m)
    assert.doesNotMatch(c.prompt, /director|\bcd\s/i)
  }
})

test('an op against the default root exports TM_ROOT=. rather than omitting it', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const { calls } = await runWave({ args: { session: 's1', worktreeDir: '/wt' }, tm })
  const ops = calls.filter(c => c.kind === 'op')
  assert.ok(ops.length >= 2)
  for (const c of ops) assert.match(c.prompt, /\( export TM_ROOT=\.; /)
})

test('read, start and job each keep their transcript small next to a job log the run never asked for', async () => {
  const tail = 'FAILED tests/test_x.py::test_case - see docs.pytest.org/en/stable/how-to/capture\n'.repeat(20)
  const tm = makeTm({
    chosen: [{ ...T1, action: 'merge' }],
    nodes: { T1: node('REVIEWED', 'merge', { outcome: 'approve', sections: tail }) },
    start: { T1: [() => (tm.set('T1', { status: 'MERGING', next_action: null }), claim('merge', { job: 'J1' }))] },
    job: {
      J1: [
        jobAt('running'),
        () => (tm.set('T1', { status: 'DONE' }), jobAt('succeeded', { result: { tail, next: null, resumed: 0 } })),
      ],
    },
  })
  const { calls, errors } = await runWave({ args: ARGS, tm })
  assert.deepEqual(errors, [])
  const ops = calls.filter(c => c.kind === 'op')
  assert.ok(tail.length > 500)
  const byOp = kind => ops.filter(c => new RegExp(` ${kind} `).test(c.cmd))
  for (const [label, kind] of [['read', 'task get'], ['start', 'task start'], ['job', 'job status']]) {
    const matched = byOp(kind)
    assert.ok(matched.length > 0, `no ${label} op ran`)
    for (const c of matched) assert.ok(c.stdout.length < 500, `${label} transcript was ${c.stdout.length} bytes: ${c.stdout.slice(0, 80)}`)
  }
})

test('every command runner is briefed on haiku and runs on it', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const { calls } = await runWave({ args: ARGS, tm })
  const ops = calls.filter(c => c.kind === 'op')
  assert.ok(ops.length >= 2)
  for (const c of ops) assert.match(c.prompt, /^Model: haiku$/m)
})

test('the dispatch guide and skill name the workflow by its plugin name, and the plugin ships this script', () => {
  const read = rel => readFileSync(new URL(`../../${rel}`, import.meta.url), 'utf8')
  const [entry] = JSON.parse(read('.claude-plugin/marketplace.json')).plugins
  const plugin = JSON.parse(read(`${entry.source}/.claude-plugin/plugin.json`))
  const name = `${plugin.name}:${meta().name}`
  assert.equal(name, 'taskmanager:tm-wave')
  assert.equal(read(`${entry.source}/workflows/tm-wave.js`), SOURCE)
  for (const doc of ['src/taskmanager/guides/dispatch.md', `${entry.source}/skills/dispatcher/SKILL.md`]) {
    const text = read(doc)
    assert.ok(text.includes(`\`Workflow({name: '${name}', args: {`), doc)
  }
})

const opTypes = calls => calls.filter(c => c.kind === 'op').map(c => c.opts.agentType)
const runnerSwitches = logs => logs.filter(l => / runner returned nothing; /.test(l))

test("commands run on the plugin's taskmanager:tm-op runner", async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const { calls, logs } = await runWave({ args: ARGS, tm })
  assert.ok(opTypes(calls).length >= 2)
  assert.deepEqual([...new Set(opTypes(calls))], ['taskmanager:tm-op'])
  assert.deepEqual(runnerSwitches(logs), [])
})

test('a session that does not know taskmanager:tm-op runs every command on tm-op', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const { calls, logs } = await runWave({ args: ARGS, tm, refuse: o => o.agentType === 'taskmanager:tm-op' })
  assert.ok(opTypes(calls).length >= 2)
  assert.deepEqual([...new Set(opTypes(calls))], ['tm-op'])
  assert.deepEqual(runnerSwitches(logs), ['version:tm: the taskmanager:tm-op runner returned nothing; tm-op takes the rest of this run'])
})

test('a session that knows neither runner type runs every command on the generic runner', async () => {
  const tm = makeTm({ chosen: [T1], nodes: { T1: node('FAILED', null) } })
  const refuse = o => o.agentType === 'taskmanager:tm-op' || o.agentType === 'tm-op'
  const { calls, logs } = await runWave({ args: ARGS, tm, refuse })
  assert.ok(opTypes(calls).length >= 2)
  assert.deepEqual([...new Set(opTypes(calls))], [undefined])
  assert.deepEqual(runnerSwitches(logs), [
    'version:tm: the taskmanager:tm-op runner returned nothing; tm-op takes the rest of this run',
    'version:tm: the tm-op runner returned nothing; the generic runner takes the rest of this run',
  ])
})

test('two commands failing on one runner type at once move past that type only', async () => {
  const T2 = { ...T1, id: 'T2' }
  const tm = makeTm({ chosen: [T1, T2], nodes: { T1: node('FAILED', null), T2: { ...node('FAILED', null), id: 'T2' } } })
  const refuse = o => o.agentType === 'taskmanager:tm-op' && o.phase !== 'Discover'
  const { calls, logs, result } = await runWave({ args: ARGS, tm, refuse })
  assert.deepEqual(result.results.map(r => r.status), ['FAILED', 'FAILED'])
  // the version, run id and discover, then each node's read and the unreserve of a node it will not claim
  assert.deepEqual(opTypes(calls), ['taskmanager:tm-op', 'taskmanager:tm-op', 'taskmanager:tm-op', 'tm-op', 'tm-op', 'tm-op', 'tm-op'])
  assert.equal(runnerSwitches(logs).length, 1)
})

test("a container fix claim covering one repository works in that repository's tree, not the container directory", async () => {
  const P1 = { id: 'P1', kind: 'plan', action: 'fix', model: 'claude-sonnet-5-5', repos: ['core'], requires: [], job: null, migration: false }
  const tm = makeTm({
    chosen: [P1],
    nodes: { P1: { ...node('REVIEWED', 'fix', { outcome: 'reject' }), id: 'P1', kind: 'plan' } },
    start: { P1: [() => (tm.set('P1', { status: 'FIXING', next_action: null }), claim('fix', { branch: 'tm/P1', worktree: '/wt/P1', worktrees: { core: '/wt/P1/core' } }))] },
  })
  const agents = () => (tm.set('P1', { status: 'FIXED', next_action: null }), 'done')
  const { work } = await runWave({ args: ARGS, tm, agents })
  assert.ok(work[0].prompt.includes('core at /wt/P1/core, based on origin/main'), work[0].prompt)
  assert.ok(!work[0].prompt.includes('Worktree: /wt/P1 '), work[0].prompt)
})

test('a claim whose runner returned nothing after the command ran is sent once, never to the next runner type', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const { ops, work } = await runWave({ args: ARGS, tm, lose: (o, cmd) => / task start /.test(cmd) })
  assert.equal(starts(ops).length, 1)
  assert.deepEqual(work, [])
})

test('a claim sent to a runner type the session rejects is not re-sent to another type', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => claim('implement', { worktree: '/wt/core-T1' })] },
  })
  const { ops } = await runWave({ args: ARGS, tm, refuse: o => o.label === 'start:T1' && o.agentType === 'taskmanager:tm-op' })
  assert.equal(starts(ops).length, 0)
})

test('a step whose agent type the session rejects is released under its claim', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const { ops, result } = await runWave({ args: { ...ARGS, agentTypes: { core: 'ghost' } }, tm, refuse: o => o.agentType === 'ghost' })
  assert.deepEqual(releases(ops), [releaseOf('k1')])
  assert.match(result.results[0].trail.join('\n'), /failed: .*ghost/)
})

test('a review whose claimed branch holds a character the shell quoting refuses is released under its claim', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'review' }],
    nodes: { T1: node('IMPLEMENTED', 'review') },
    start: { T1: [() => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review', { branch: 'tm/T1+hotfix' }))] },
  })
  const { ops, work } = await runWave({ args: ARGS, tm })
  assert.deepEqual(work, [])
  assert.deepEqual(releases(ops), [releaseOf('k1')])
})

test('a landing agent that throws releases the claim that parked the job', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'sync' }],
    nodes: { T1: node('MERGING', 'sync') },
    start: { T1: [claim('sync', { job: 'J1' })] },
    parked: ['J1'],
    job: { J1: [jobAt('needs_agent')] },
  })
  const { ops } = await runWave({ args: ARGS, tm, agents: () => { throw new Error('ghost') } })
  assert.deepEqual(releases(ops), [releaseOf('k1')])
})

test("a review's scratch worktree path is unique to the claim, so a dead reviewer's leftover cannot block the next round", async () => {
  const scratchFor = async token => {
    const tm = makeTm({
      chosen: [{ ...T1, action: 'review' }],
      nodes: { T1: node('IMPLEMENTED', 'review') },
      start: { T1: [() => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review', { token }))] },
    })
    const { work } = await runWave({ args: ARGS, tm, agents: () => (tm.set('T1', { status: 'REVIEWED', next_action: null }), 'done') })
    return work[0].prompt.match(/worktree add --no-checkout --detach (\S+) /)[1]
  }
  assert.equal(await scratchFor('k1'), '/wt/core-T1-review-k1')
  assert.equal(await scratchFor('k2'), '/wt/core-T1-review-k2')
})

const workOf = async (tm, agents, args = ARGS) => (await runWave({ args, tm, agents })).work

const stoppedLanding = kind => {
  const stopped = jobAt('needs_agent', { id: 'J1', kind, target: 'tm/P1', step: 'build', result: 'conflict' })
  const tm = makeTm({
    chosen: [{ ...T1, action: 'merge' }],
    nodes: { T1: node('REVIEWED', 'merge', { outcome: 'approve', merge: 'parent' }) },
    start: {
      T1: kind === 'sync'
        ? [json({ action: 'blocked', reason: 'syncing tm/P1', job: 'J1' }, 3), claim('sync', { job: 'J1', base: 'tm/P1' })]
        : [
            () => (tm.set('T1', { status: 'MERGING', next_action: null }), claim('merge', { job: 'J1' })),
            () => (tm.set('T1', { next_action: null }), claim('merge', { job: 'J1', token: 'k2' })),
          ],
    },
    job: { J1: [() => (tm.set('T1', { next_action: 'merge' }), stopped), stopped, jobAt('running', { id: 'J1', kind }), jobAt('succeeded', { id: 'J1', kind })] },
  })
  return tm
}

for (const kind of ['merge', 'sync']) {
  test(`a ${kind} agent's prompt reads the merge guide whole, offers the blocked release and the resume forms tm accepts on it`, async () => {
    const tm = stoppedLanding(kind)
    const agents = (prompt, opts) => (/-agent:/.test(opts.label) && tm.resume('J1'), 'done')
    await runWave({ args: ARGS, tm, agents })
    const second = await runWave({ args: ARGS, tm, agents })
    const prompt = second.work.find(w => /-agent:/.test(w.opts.label))?.prompt
    assert.ok(prompt, 'a landing agent ran')
    const token = kind === 'merge' ? 'k2' : 'k1'
    assert.ok(prompt.includes('Read tm guide merge and follow it.'), prompt)
    assert.ok(!prompt.includes('from the step after its claim'), prompt)
    assert.ok(prompt.includes(`tm task release T1 --agent wf-s1-T1 --token ${token} --blocked naming the decision or condition its node waits on`), prompt)
    assert.ok(prompt.includes(`tm task heartbeat T1 --agent wf-s1-T1 --token ${token} -- <command>`), prompt)
    assert.ok(prompt.includes('keeps its lease itself'), prompt)
    assert.ok(prompt.includes(`tm section append T1:merge --agent wf-s1-T1 --token ${token} --file <path> before the resume or the release`), prompt)
    assert.ok(prompt.includes(`--push --tip-failing <ids> --base-failing <ids>`), prompt)
    assert.equal(prompt.includes('--own-defect "<finding>"'), kind === 'merge', prompt)
    assert.ok(!prompt.includes('<container-id>'), prompt)
    assert.equal(prompt.includes('neither side of the merge is its work'), kind === 'sync', prompt)
    assert.ok(!prompt.includes('one line'), prompt)
  })
}

test('an investigate prompt offers the owner-decision release and no release on an edge or a condition', async () => {
  const tm = investigating()
  const [w] = await workOf(tm, () => (tm.set('T1', { status: 'FAILED', next_action: null }), 'done'))
  assert.ok(w.prompt.includes('tm task release T1 --agent wf-s1-T1 --token k1 --blocked --decision'), w.prompt)
  assert.ok(!w.prompt.includes('naming the edge'), w.prompt)
  assert.ok(!w.prompt.includes('Report:'), w.prompt)
})

test('an implement prompt shows the heartbeat with the lease flags, the gate lane for what it is, and a git form for the worktree', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
  })
  const [w] = await workOf(tm, () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done'), { ...ARGS, gateLane: 'ssh runner' })
  assert.ok(w.prompt.includes('tm task heartbeat T1 --agent wf-s1-T1 --token k1 -- <command>'), w.prompt)
  assert.ok(w.prompt.includes('Gate lane, where every suite, build or gate you run goes: ssh runner'), w.prompt)
  assert.ok(w.prompt.includes('git -C <worktree>'), w.prompt)
  assert.ok(w.prompt.includes('Sections:'), w.prompt)
})

test('a split review: repository reviewers get an exit for a question the code cannot answer that never releases, and the seam reviewer asks only the seam', async () => {
  const tm = containerSpec(['a', 'b'])
  const [a, , seam] = (await workOf(tm, closesOn(tm), { ...ARGS, reviewerTypes: REVIEWERS })).map(w => w.prompt)
  assert.ok(a.includes('A question the code cannot answer is not a finding: name it in your reply.'), a)
  assert.ok(a.includes('Never release the step'), a)
  assert.ok(a.includes('read it as a whole'), a)
  assert.ok(a.includes('read the whole diff') || a.includes('then end your turn'), a)
  assert.ok(!a.includes('then close the step'), a)
  assert.ok(seam.includes('asked of what is true only between the repositories'), seam)
  assert.ok(!seam.includes('every question on every change'), seam)
})

test('a one-repository container review reads every part whole as well as what lies between parts', async () => {
  const tm = containerSpec(['a'])
  const [w] = await workOf(tm, closesOn(tm), { ...ARGS, reviewerTypes: REVIEWERS })
  assert.ok(w.prompt.includes('read every part whole'), w.prompt)
  assert.ok(!w.prompt.includes('only between its parts'), w.prompt)
})

test('a re-review names no finding-add line, and tells the reviewer to record none of its own', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'review' }],
    nodes: { T1: node('FIXED', 'review', { outcome: 'reject' }) },
    start: { T1: [() => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review')) ] },
  })
  const [w] = await workOf(tm, () => (tm.set('T1', { status: 'REVIEWED', next_action: null }), 'done'), { ...ARGS, reviewerTypes: REVIEWERS })
  assert.ok(w.prompt.includes('Record no finding of your own'), w.prompt)
  assert.ok(!w.prompt.includes('finding add'), w.prompt)
})

test('a review of a sparse repository sets the claimed cone between the add and the reset', async () => {
  const tm = makeTm({
    chosen: [{ ...T1, action: 'review' }],
    nodes: { T1: node('IMPLEMENTED', 'review') },
    start: { T1: [() => (tm.set('T1', { status: 'REVIEWING', next_action: null }), claim('review', { sparse: { core: ['cobertura/A', 'schema'] } }))] },
  })
  const { work } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents: () => (tm.set('T1', { status: 'REVIEWED', next_action: null }), 'done') })
  assert.ok(work[0].prompt.includes('worktree add --no-checkout --detach /wt/core-T1-review-k1 tm/T1, then git -C /wt/core-T1-review-k1 sparse-checkout set --cone -- cobertura/A schema, then git -C /wt/core-T1-review-k1 reset --hard -q'), work[0].prompt)
})

test('a claim rebuilt from its lease keeps the sparse map', async () => {
  const lease = { ...LEASE, sparse: { core: ['cobertura/A'] } }
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement', { lease }) },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
    reshape: dropAByte,
  })
  const { work } = await runWave({ args: ARGS, tm, agents: () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done') })
  assert.ok(work[0].prompt.includes('Sparse checkout in core: cobertura/A.'), work[0].prompt)
})

const WIDEN = (tree, repo, dirs) => `Sparse checkout in ${repo}: ${dirs}. Before reading or writing a path outside it, run git -C ${tree} sparse-checkout add <dir>; resolve a conflict outside it with git add --sparse <path>.`

test('implement, fix and land prompts name the cone of each sparse repository and how to widen it', async () => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: {
      T1: [
        () => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1', sparse: { core: ['cobertura/A', 'schema'] } })),
        () => (tm.set('T1', { status: 'FIXING', next_action: null }), claim('fix', { worktree: '/wt/core-T1', sparse: { core: [] } })),
        () => (tm.set('T1', { status: 'MERGING', next_action: null }), claim('merge', { job: 'J1' })),
        () => (tm.set('T1', { next_action: null }), claim('merge', { job: 'J1', token: 'k2', sparse: { core: ['cobertura/A'] } })),
      ],
    },
    job: {
      J1: [
        () => (tm.set('T1', { next_action: 'merge' }), jobAt('needs_agent', { step: 'build', result: 'conflict' })),
        jobAt('needs_agent', { step: 'build', result: 'conflict' }),
        jobAt('running'),
        () => (tm.set('T1', { status: 'DONE' }), jobAt('succeeded')),
      ],
    },
  })
  const agents = (prompt, opts) => {
    if (opts.label === 'merge-agent:T1') tm.resume('J1')
    if (opts.label === 'implement:T1') tm.set('T1', { status: 'IMPLEMENTED', next_action: 'fix', outcome: 'reject' })
    if (opts.label === 'fix:T1') tm.set('T1', { status: 'REVIEWED', next_action: 'merge', outcome: 'approve' })
    return 'done'
  }
  const work = []
  for (let i = 0; i < 4; i++) work.push(...(await runWave({ args: ARGS, tm, agents })).work)
  const byLabel = Object.fromEntries(work.map(w => [w.opts.label, w.prompt]))
  assert.ok(byLabel['implement:T1'].includes(WIDEN('/wt/core-T1', 'core', 'cobertura/A, schema')), byLabel['implement:T1'])
  assert.ok(byLabel['fix:T1'].includes(WIDEN('/wt/core-T1', 'core', 'only the files at its root')), byLabel['fix:T1'])
  assert.ok(byLabel['merge-agent:T1'].includes(`${'Worktree: /est/.worktrees/land-T1'}`), byLabel['merge-agent:T1'])
  assert.ok(byLabel['merge-agent:T1'].includes(WIDEN('/est/.worktrees/land-T1', 'core', 'cobertura/A')), byLabel['merge-agent:T1'])
})

const rulesRun = async (extra, args = { ...ARGS, rulesDir: '/r' }) => {
  const tm = makeTm({
    chosen: [T1],
    nodes: { T1: node('READY', 'implement') },
    start: { T1: [() => (tm.set('T1', { status: 'IMPLEMENTING', next_action: null }), claim('implement', { worktree: '/wt/core-T1' }))] },
    ...extra,
  })
  const run = await runWave({ args, tm, agents: () => (tm.set('T1', { status: 'IMPLEMENTED', next_action: null }), 'done') })
  return { ops: run.ops, rules: run.work[0].prompt.split('\n').filter(l => l.startsWith('Rules:')) }
}

test('the rules line lists the files tm rules names for the node', async () => {
  const { rules } = await rulesRun({ rules: { T1: ['a.md', 'b.md'] } })
  assert.deepEqual(rules, ['Rules: read /r/a.md, /r/b.md yourself before your first edit or probe; path-scoped rules do not load in a worktree.'])
})

test('a node no rule file applies to gets no rules line', async () => {
  assert.deepEqual((await rulesRun({ rules: { T1: [] } })).rules, [])
})

test('a tm rules that fails leaves the agent the whole directory', async () => {
  const { rules } = await rulesRun({ rulesExit: 1 })
  assert.deepEqual(rules, ['Rules: read every file in /r yourself before your first edit or probe; path-scoped rules do not load in a worktree.'])
})

test('without rulesDir tm rules is never run and the prompt has no rules line', async () => {
  const { ops, rules } = await rulesRun({}, ARGS)
  assert.deepEqual(rules, [])
  assert.ok(!ops.some(c => / rules /.test(c)))
})

test('a container reviewer and the seam reviewer may list the nodes under it, and each may read a job', async () => {
  const tm = containerSpec(['a', 'b'])
  const { work } = await runWave({ args: { ...ARGS, reviewerTypes: REVIEWERS }, tm, agents: closesOn(tm) })
  const isolation = prompt => prompt.split('\n').find(l => l.startsWith('Isolation:'))
  const [a, , seam] = work.map(w => isolation(w.prompt))
  for (const verb of ['task list', 'plan list', 'job status']) assert.ok(a.includes(verb), `${verb}: ${a}`)
  for (const verb of ['task list', 'plan list', 'job status']) assert.ok(seam.includes(verb), `${verb}: ${seam}`)
})
