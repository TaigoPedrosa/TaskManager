export const meta = {
  name: 'tm-wave',
  description: 'Choose claimable tm nodes, claim each one\'s next step, run it, and stop: tm task start names the step and its model, an agent does it and closes it, a landing runs as a tm job, and the next tick claims the next step',
  whenToUse: 'Dispatcher tick. args: {session, worktreeDir, specs, maxBatch, exclude, holdMerge, root, tm, agentTypes, reviewerTypes, capabilities, preamble, rulesDir, gateLane, models}. session is required; worktreeDir defaults to the worktree_dir config key; specs defaults to every spec; the width is the dispatch.slots config key; root defaults to the session cwd and tm to the tm on PATH; agentTypes (repo -> agent type for implement and fix), reviewerTypes ({task, rereview, container} -> agent type), capabilities (agent type -> the requires values it serves), preamble (repo -> a line prepended to its briefs, plus a "default" key) and rulesDir default to none; gateLane (a string, or repo -> text with a "default" key; `{task}` becomes the node id) defaults to none; models (model id -> model id) is an alias map applied to the model a claim names, which tm resolves for the claude-code harness (haiku, sonnet or opus for the light, standard and strong tiers unless harnesses.claude-code.models.<tier> maps one); a model it does not list runs as named.',
  phases: [
    { title: 'Discover', detail: '`tm wave discover` chooses the batch', model: 'haiku' },
    { title: 'Claim', detail: 'tm task get and tm task start, and a release when a step is left open', model: 'haiku' },
    { title: 'Implement' },
    { title: 'Review' },
    { title: 'Fix' },
    { title: 'Land', detail: 'tm job status until a landing or sync leaves running', model: 'haiku' },
    { title: 'Land agent', detail: 'a landing or sync tm stopped for an agent' },
  ],
}

const A = args || {}
const SESSION = A.session
// Without one, tm task start cuts worktrees where the estate's worktree_dir config says.
const WT = A.worktreeDir || null
if (!SESSION) throw new Error('args.session is required')
const RETIRED = {
  release: 'a node waits only on what tm task release --blocked names, and the workflow holds nothing',
  maxFixRounds: 'tm counts fix rounds itself; set max_fix_rounds with tm config set',
  slots: 'the width is the dispatch.slots config key; run tm config set dispatch.slots <n>',
  maxStrong: 'the strong cap is the dispatch.max_strong config key; run tm config set dispatch.max_strong <n>',
}
for (const key of Object.keys(RETIRED)) {
  if (key in A) throw new Error(`args.${key} is no longer read: ${RETIRED[key]}`)
}
const SPECS = A.specs || []
const HOLD_MERGE = new Set(A.holdMerge || [])

// The tm root a bare command runs against; a caller with no fixed estate path leaves this out
// and every op runs from wherever the dispatching session already sits.
const ROOT = A.root || '.'
// tm resolves each claim's model for claude-code, whose profile maps every tier, and the agent
// runs on it unchanged unless args.models aliases it.
const HARNESS = 'claude-code'
const MODELS = A.models || {}
const modelOf = m => (Object.hasOwn(MODELS, m) ? MODELS[m] : m)
// repo -> agent type for implement and fix; a repo missing here gets the harness default.
const AGENT_TYPE = A.agentTypes || {}
// {task, rereview, container} -> agent type for a first task review, a review after a fix, and a
// plan's or spec's review.
const REVIEWER = A.reviewerTypes || {}
// agent type -> the `requires` values it can serve; a type not listed serves none.
const CAPS = A.capabilities || {}
const PREAMBLE = A.preamble || {}
const RULES_DIR = A.rulesDir || null
// Many concurrent agents running suites on one machine starve each other, so a project with a
// remote runner names it here and every implement, review and fix brief carries it.
const GATE_LANE = typeof A.gateLane === 'string' ? { default: A.gateLane } : A.gateLane || {}

const SAFE = /^[A-Za-z0-9._\/-]+$/
const q = s => {
  if (!SAFE.test(String(s))) throw new Error(`refusing to interpolate ${JSON.stringify(s)}`)
  return s
}
const TM = q(A.tm || 'tm')
// `.` is the one SAFE character an ERE reads as more than itself; `[.]` survives single quotes.
const literal = s => q(s).replaceAll('.', '[.]')

// tm job status --wait returns inside the runner's 10-minute command limit; a job still running
// after MAX_POLLS waits keeps running on its own and a later tick picks it up.
const WAIT_SECONDS = 540
const MAX_POLLS = 8
const TERMINAL = new Set(['COMPLETED', 'DEFERRED', 'ABANDONED', 'SUPERSEDED'])
const CLAIMED = { implement: 'IMPLEMENTING', review: 'REVIEWING', fix: 'FIXING', investigate: 'INVESTIGATING' }
const ACTIONS = ['implement', 'review', 'fix', 'investigate', 'merge', 'sync']
const PHASE = { run: 'Discover', discover: 'Discover', unreserve: 'Claim', read: 'Claim', start: 'Claim', release: 'Claim', job: 'Land' }
const WORK_PHASE = { implement: 'Implement', review: 'Review', fix: 'Fix', investigate: 'Investigate' }

// The plugin registers the runner as taskmanager:tm-op, and a copy under a project's or user's own
// agents as tm-op. A type the session does not know fails, so the first failure of each hands
// this and every later command to the next, and the last to the generic runner.
let opTypes = ['taskmanager:tm-op', 'tm-op']
// `once` is a command that must not run twice (a claim): it goes to the current runner type and
// is never re-sent, since a failure after the command ran looks the same as an unknown type.
async function runner(prompt, opts, once) {
  if (once) return agent(prompt, opTypes.length ? { ...opts, agentType: opTypes[0] } : opts).catch(() => null)
  while (opTypes.length) {
    const type = opTypes[0]
    const r = await agent(prompt, { ...opts, agentType: type }).catch(() => null)
    if (r) return r
    // A concurrent command may already have moved past this type.
    if (opTypes[0] !== type) continue
    opTypes = opTypes.slice(1)
    log(`${opts.label}: the ${type} runner returned nothing; ${opTypes[0] ?? 'the generic runner'} takes the rest of this run`)
  }
  return agent(prompt, opts)
}

// The script has no shell: a runner agent executes a command the script composed, and the
// __EXIT sentinel is parsed from its stdout rather than trusting the runner's own account.
// The command exports TM_ROOT ahead of itself so every workflow tm call names its estate whatever
// the runner's own cwd happens to be, rather than depending on the runner starting somewhere in
// particular. `shape` (last group: the exit code) doubles as the schema pattern that rejects a
// transcription of the wrong shape before the script sees it; `valid` rejects one of the right
// shape but wrong bytes, and either rejection is retried while attempts remain.
async function op(kind, id, cmd, shape, { attempts = 2, long = false, once = false, valid = () => true } = {}) {
  const schema = { type: 'object', properties: { stdout: { type: 'string', pattern: shape.source } }, required: ['stdout'] }
  const timeout = long ? ' Set the Bash tool timeout to 600000 ms: the command waits up to nine minutes.' : ''
  for (let attempt = 0; attempt < attempts; attempt++) {
    const r = await runner(`tm-task: none — command runner for the tm-wave workflow
Model: haiku
Run this exact command once with the Bash tool, changing nothing in it, and run no other command.${timeout}

( export TM_ROOT=${q(ROOT)}; ${cmd} ); echo "__EXIT:$?"

Return its complete stdout, character for character, in the stdout field: every line, unparsed and unreformatted, even where a line is JSON.`,
      { label: `${kind}:${id}`, phase: PHASE[kind], model: 'haiku', effort: 'low', schema }, once)
    const m = r && typeof r.stdout === 'string' && r.stdout.match(shape)
    if (m && valid(m)) return { exit: Number(m[m.length - 1]), m }
  }
  return null
}

// POSIX cksum (CRC-32 over the bytes, then the length), exactly as `cksum` prints it. The runner
// pipes through the stock tool rather than a hash written into the command, because a model runner
// has rewritten such code before executing it, and every claim it touched was released.
function cksum(s) {
  const bytes = unescape(encodeURIComponent(s))
  let crc = 0
  const step = b => {
    crc = (crc ^ (b << 24)) >>> 0
    for (let i = 0; i < 8; i++) crc = crc & 0x80000000 ? ((crc << 1) ^ 0x04C11DB7) >>> 0 : (crc << 1) >>> 0
  }
  for (let i = 0; i < bytes.length; i++) step(bytes.charCodeAt(i))
  for (let n = bytes.length; n > 0; n = Math.floor(n / 256)) step(n & 0xff)
  return `${(~crc) >>> 0} ${bytes.length}`
}

// `$(…)` strips every trailing newline, so the payload never ends in one: a blank line the runner
// adds before __CHECK or __EXIT is not payload, and the lazy group leaves it out of the cksum.
const checked = cmd => `out=$(${cmd} 2>&1); rc=$?; printf '%s\\n' "$out"; printf '__CHECK '; printf '%s' "$out" | cksum; exit $rc`
const CHECKED = /^([\s\S]*?)\n+__CHECK (\d+ \d+)\n+__EXIT:(\d+)\s*$/

// A tm command whose stdout is JSON, checked against a cksum the same shell computed over the same
// bytes, so a paraphrased field never reaches a decision.
async function opJson(kind, id, cmd, opts = {}) {
  const r = await op(kind, id,
    checked(cmd),
    CHECKED,
    { ...opts, valid: m => cksum(m[1]) === m[2] })
  if (!r) return null
  let data = null
  try {
    data = JSON.parse(r.m[1])
  } catch (e) {
    data = null
  }
  return { exit: r.exit, data, text: r.m[1] }
}

// One id for the whole run, the same on every discovery attempt: tm replaces the reservations an
// earlier attempt of the run took, so a retry after a lost transcript chooses those nodes again.
// The script has no clock or randomness of its own, and a resumed run replays this id.
async function runId() {
  const r = await op('run', 'id', "od -An -N16 -tx1 /dev/urandom | tr -d ' \\n'; echo", /^([0-9a-f]{32})\n+__EXIT:(\d+)\s*$/)
  return r ? r.m[1] : null
}

// `--lines` keeps the runner echoing short quote-free lines: a haiku runner retyping nested JSON
// into a structured field drops keys. Returns the batch, or null when the transcription fails
// its exit code or the shell's cksum.
async function discover(attempt, run) {
  const cmd = [
    `${TM} wave discover --lines --reserve ${q(run)}`,
    ...SPECS.map(s => `--spec ${q(s)}`),
    `--session ${q(SESSION)}`,
    `--harness ${HARNESS}`,
    ...(A.exclude || []).map(x => `--exclude ${q(x)}`),
    ...[...HOLD_MERGE].map(x => `--hold-merge ${q(x)}`),
  ].join(' ')
  const r = await op('discover', `attempt-${attempt}`,
    checked(cmd),
    CHECKED,
    { attempts: 1, valid: m => cksum(m[1]) === m[2] })
  if (!r) return null
  if (r.exit !== 0) {
    log(`discovery attempt ${attempt} exited ${r.exit}: ${r.m[1].split('\n')[0]}`)
    return null
  }
  const plan = { chosen: [], held: [], waiting_for_slot: 0 }
  const list = v => (v === '-' ? [] : v.split(','))
  for (const line of r.m[1].split('\n')) {
    const [tag, ...f] = line.trim().split(' ')
    if (tag === 'N' && f.length === 6) {
      plan.chosen.push({ id: f[0], action: f[1], model: f[2], kind: f[3], repos: list(f[4]), requires: list(f[5]) })
    } else if (tag === 'H') plan.held.push(f.join(' '))
    else if (tag === 'W') plan.waiting_for_slot = Number(f[0])
    else if (tag) return null
  }
  return plan
}

// Only tm task start deletes a reservation, so ids this run will not claim are freed here rather
// than sitting out the 600 s and filling the estate's dispatch.slots.
async function unreserve(ids, label) {
  const r = await op('unreserve', label, `${TM} wave unreserve --session ${q(SESSION)} ${ids.map(q).join(' ')} >/dev/null 2>&1`, /^__EXIT:(\d+)\s*$/)
  if (!r || r.exit !== 0) log(`unreserve ${ids.join(', ')}: tm refused or the runner failed; the reservations lapse in 600 s`)
}

const agentName = n => `wf-${q(SESSION)}-${q(n.id)}`
// Every tick of a session claims a node under the same agent name, so the claim's token is what
// tells this claim's step apart from a later claim of the same node.
const owner = (n, token) => `--agent ${agentName(n)}${token ? ` --token ${q(token)}` : ''}`
const clip = v => String((typeof v === 'string' ? v : JSON.stringify(v)) ?? '').replace(/\s+/g, ' ').slice(0, 300)
// The harness's default agent reaches every connected tool, so a node needing a capability the
// preferred type is not known to serve goes to the default instead.
const pickType = (type, requires = []) => (requires.every(x => (CAPS[type] || []).includes(x)) ? type : undefined)

// Only these: run() and work() read status, next_action, outcome and merge off what this
// returns, and nothing else -- a node's sections and job logs are the bulk of the row.
const READ_FIELDS = 'status,next_action,outcome,merge'

async function read(n) {
  const r = await opJson('read', n.id, `${TM} task get ${q(n.id)} --json --fields ${READ_FIELDS}`)
  return r && r.exit === 0 && r.data && typeof r.data.status === 'string' ? r.data : null
}

// A container's id and every id under it: a spec's plans and tasks, or a plan's tasks. Null when a
// list cannot be read, since a review scoped without a child's landing never reads that child.
// ponytail: whole list rows go through the runner's transcript; a --fields on tm task list and
// tm plan list would cut a large spec's to its ids.
async function lineage(n) {
  if (n.kind === 'task') return [q(n.id)]
  const ids = [q(n.id)]
  const queue = [[n.id, n.kind]]
  const rows = async list => {
    const r = await opJson('read', n.id, `${TM} ${list} --json`)
    return r && r.exit === 0 && Array.isArray(r.data) ? r.data.map(row => q(row.id)) : null
  }
  // Both list verbs return direct children only, and plans nest, so every plan found is listed in turn.
  while (queue.length) {
    const [id, kind] = queue.shift()
    const plans = await rows(`plan list --spec ${q(id)}`)
    const tasks = await rows(`task list --${kind === 'spec' ? 'spec' : 'plan'} ${q(id)}`)
    if (!plans || !tasks) return null
    for (const p of plans) if (!ids.includes(p)) (ids.push(p), queue.push([p, 'plan']))
    for (const t of tasks) if (!ids.includes(t)) ids.push(t)
  }
  return ids
}

// Only this claim's own lease is released: tm refuses --agent and --token for any other, so a
// release racing a later claim of the node changes nothing.
async function release(n, trail, why, token) {
  const r = await op('release', n.id, checked(`{ ${TM} task release ${q(n.id)} ${owner(n, token)} >/dev/null; }`), CHECKED, { valid: m => cksum(m[1]) === m[2] })
  let note = ''
  if (!r) note = ' (the runner failed; tm run sweep returns the step once its lease expires)'
  else if (r.exit !== 0) note = ` (tm refused the release: ${r.m[1].split('\n').filter(l => l.trim()).pop() ?? `exit ${r.exit}`})`
  trail.push(`released, ${why}${note}`)
}

// The claim tm granted, rebuilt from the node's live lease when the runner's copy of tm task start's
// output was unreadable: a lease of this run's agent is the claim, and nothing else is released.
// A merge or sync claim needs the job it handed over, which a lease does not name, so it is not
// rebuilt and not released either, and neither is a node whose lease could not be read.
async function granted(n) {
  const r = await opJson('read', n.id, `${TM} task get ${q(n.id)} --json --fields lease`)
  if (!r || r.exit !== 0 || !r.data) return { held: true }
  const l = r.data.lease
  if (!l || l.agent_id !== agentName(n)) return null
  if (!(l.action in CLAIMED)) return { held: true }
  // Releasing would let the next claim clear a cut whose tm task start may still be running.
  if ((l.action === 'implement' || l.action === 'fix') && !l.worktree_path) return { held: true }
  const repos = l.repos || n.repos || []
  return {
    action: l.action,
    model: n.model,
    route: l.route,
    token: l.token,
    branch: l.branch_name,
    worktree: l.worktree_path,
    worktrees: l.worktrees || {},
    repos,
    bases: l.bases,
    base: repos.length ? (l.bases || {})[repos[0]] : undefined,
    remotes: l.remotes,
    squashes: l.squashes || {},
    sparse: l.sparse || {},
    job: null,
    codegraph: [],
  }
}

// The cone each sparse repository's tree holds, and how an agent widens it.
const coneLines = (c, treeOf) => Object.entries(c.sparse || {}).map(([r, dirs]) =>
  `\nSparse checkout in ${q(r)}: ${dirs.length ? dirs.map(q).join(', ') : 'only the files at its root'}. Before reading or writing a path outside it, run git -C ${treeOf(r)} sparse-checkout add <dir>; resolve a conflict outside it with git add --sparse <path>.`).join('')

// A claim is a write, so it is never retried: a second attempt would find the first one's lease.
async function start(n, trail) {
  const r = await opJson('start', n.id,
    `${TM} task start ${q(n.id)} --agent ${agentName(n)} --session ${q(SESSION)}${WT ? ` --worktree-dir ${q(WT)}` : ''} --harness ${HARNESS} --json`,
    { attempts: 1, once: true, long: true })
  if (!r) {
    const held = await granted(n)
    if (held && held.held) {
      trail.push('its claim could not be read; the lease it holds lapses unless an agent takes the step over')
      return null
    }
    if (held) return held
    await release(n, trail, 'its claim could not be read')
    // The runner may have died before tm task start ran, which would have freed the reservation.
    await unreserve([n.id], n.id)
    return null
  }
  const d = r.data || {}
  if (r.exit === 3 || d.action === 'blocked') return { ...d, action: 'blocked', reason: d.reason || 'tm task start exited 3' }
  if (r.exit !== 0) {
    trail.push(`claim refused: ${clip(r.text)}`)
    return null
  }
  if (!ACTIONS.includes(d.action)) {
    await release(n, trail, `its claim printed no step: ${clip(r.text)}`)
    return null
  }
  return d
}

// Only these: land() reads state, kind, repo, target, step and worktree off what this returns,
// and from result only next and resumed -- a stopped job's own summary is the bulk of its row, and
// the merge agent reads that itself with `tm job status`.
const JOB_FIELDS = 'state,kind,repo,target,step,worktree,result.next,result.resumed'

async function job(n, id, wait) {
  const r = await opJson('job', n.id,
    `${TM} job status ${q(id)}${wait ? ` --wait ${WAIT_SECONDS}` : ''} --fields ${JOB_FIELDS}`, { long: wait })
  return r && r.exit === 0 && r.data && typeof r.data.state === 'string' ? r.data : null
}

// --agent and --token name the lease this claim took, so tm refuses the close once it is gone.
const close = (n, c) => ({
  implement: `${TM} task complete ${n.id} ${owner(n, c.token)}`,
  fix: `${TM} task complete ${n.id} ${owner(n, c.token)}`,
  investigate: `${TM} task complete ${n.id} ${owner(n, c.token)}`,
  review: `${TM} task review ${n.id} ${owner(n, c.token)} --approve or --reject (tm refuses either until each finding is recorded with ${TM} finding add, or --clean when there is none)`,
  merge: `${TM} job resume ${c.job} ${owner(n, c.token)}`,
  sync: `${TM} job resume ${c.job} ${owner(n, c.token)}`,
})[c.action]

// A reviewer reads code only: it gets no brief line, no section rules and no notes, and `closes`
// says whether it ends the step or leaves that to the seam reviewer.
const head = (n, c, model, role, { closes = true } = {}) => {
  const review = role === 'review'
  const repo = (c.repos || n.repos || [])[0]
  const preamble = PREAMBLE[repo] ?? PREAMBLE.default ?? ''
  const rules = RULES_DIR
    ? `\nRules: read every file in ${RULES_DIR} yourself before your first edit or probe; path-scoped rules do not load in a worktree.`
    : ''
  // `{task}` in a lane becomes this node's id, so a runner that tags its jobs can name them after it.
  const lane = (GATE_LANE[repo] ?? GATE_LANE.default ?? '').replaceAll('{task}', n.id)
  const gate = lane ? `\nGate lane: ${lane}` : ''
  const requires = n.requires || []
  const needs = requires.length ? `\nRequires: ${requires.join(', ')}; load the tools that provide it with ToolSearch before the first step that needs them.` : ''
  // Implement and fix claims print these for their worktree, a review claim for the commit under review; tm's own wording reaches the agent.
  const codegraph = (c.codegraph || []).map(line => `\ncodegraph: ${line}`).join('')
  const blocked = c.action in CLAIMED && closes
    ? `, or, when something outside this step must happen first, with ${TM} task release ${n.id} ${owner(n, c.token)} --blocked naming the edge, decision or condition it waits on`
    : ''
  // Every agent of a session shares one scratchpad; a script one writes at its top level is
  // overwritten by the next agent that picks the same name.
  const scratch = `${n.id}-${c.action}${c.token ? `-${c.token}` : ''}/`
  const closing = closes
    ? `Close the step with ${close(n, c)}${blocked}.`
    : `You do not close the step: the seam reviewer does, after every repository's reviewer has recorded its findings.`
  const reads = review
    ? `\nIsolation: judge the code as it stands. Read neither the node's brief, its notes, the spec, the design nor the plan; run no tm command but ${TM} guide review, ${TM} finding add, finding list, finding reopen and task heartbeat, ${TM} task list and plan list only to name the nodes under a container landed without a squash${closes ? `, and the one that closes the step` : ''}.${codegraph}`
    : `\nBrief: tm render ${n.id} --view subagent${codegraph}`
  const sections = review
    ? ''
    : `\nSections: before any tm section set, tm section get the same key. Append an entry to :merge; rewrite any other section whole, in the present tense, with every sentence it overrides gone.`
  return `${preamble ? preamble + '\n' : ''}tm-task: ${n.id}
Model: ${model}
The tm-wave workflow claimed this ${c.action} step for you: never run tm task start, and never claim or release any other node. Read tm guide ${role} and follow it from the step after its claim. ${closing}${reads}${rules}${gate}${needs}${sections}
Waiting: never end your turn while a command you started in the background still runs; wait for it in the foreground, or with Monitor past 10 minutes, read its result, then close the step. Run a build, gate or test that may run or queue for minutes as ${TM} task heartbeat ${n.id} -- <command>: it keeps the lease alive until the command exits, and exits with its code.
Scratch files: write every script, log and temporary file under ${scratch} in your scratchpad directory (your temp directory if you have none), never at its top level; other agents share it, so never read, overwrite or delete anything outside that folder.`
}

async function work(n, c, s, trail) {
  const model = modelOf(c.model)
  const repos = c.repos || []
  // A claim's base is a branch name, one per repository in `bases`, since a container's
  // repositories can land on different default branches. A parent's branch is local to the
  // shared clones, while a chain's top target is read as fetched from the repository's remote,
  // or locally where `repos.<repo>.remote` is null. A tm whose claim prints no `remotes` reads origin.
  const baseOf = r => (c.bases && c.bases[r]) || c.base
  const remoteOf = r => c.remotes && r in c.remotes ? c.remotes[r] : 'origin'
  const refOf = r => s.merge === 'parent' || !remoteOf(r) ? baseOf(r) : `${remoteOf(r)}/${baseOf(r)}`
  let type = AGENT_TYPE[repos[0]]
  let body
  const parts = []
  if (c.action === 'review') {
    // Only a sensitive fix is reviewed again, container or task, and that review never widens past
    // the open findings.
    const again = s.status === 'FIXED'
    const landed = s.status === 'LANDED'
    const container = !again && n.kind !== 'task'
    type = REVIEWER[container ? 'container' : again ? 'rereview' : 'task']
    // The state under review, checked out detached in each repository: the target a landed node
    // squashed onto, or the node's own branch.
    const wtDir = WT || `<the directory ${TM} config get worktree_dir names>`
    // The claim's token keeps a worktree an earlier claim's dead reviewer left behind from taking
    // the path; every reviewer of this claim shares the token, so the seam reviewer's role keeps
    // a repository reviewer's leftover from taking its path.
    const tag = c.token ? `-${q(c.token)}` : ''
    const treeOf = (r, role) => `${wtDir}/${q(r)}-${n.id}-review${role}${tag}`
    const stateOf = r => (landed ? refOf(r) : q(c.branch))
    // A landing that squashed names its commit, which holds the whole node however far the target
    // has moved since. A container landed as merges is read through every landing merge under it,
    // each against its first parent; a grep names no revision, so a merge that is not there prints
    // nothing rather than failing.
    const squashes = c.squashes || {}
    const merged = landed && !again && repos.some(r => !squashes[r])
    const family = merged ? await lineage(n) : []
    if (!family) {
      await release(n, trail, 'the nodes under it could not be read', c.token)
      return read(n)
    }
    const rangeOf = r => again || !landed
      ? `diff ${q(refOf(r))}...HEAD`
      : squashes[r]
        ? `show ${q(squashes[r])}`
        : `log -p --diff-merges=first-parent -E --grep '^merge[(](${family.map(literal).join('|')})[)]: land [^ ]+ on ${literal(baseOf(r))}$' HEAD --`
    const sparse = c.sparse || {}
    const cone = (r, role) => sparse[r] ? `, then git -C ${treeOf(r, role)} sparse-checkout set --cone -- ${sparse[r].map(q).join(' ')}` : ''
    const cut = (rs, role = '') => `Worktree${rs.length > 1 ? 's' : ''}, detached at the state under review: ${rs.map(r => `${r} at ${treeOf(r, role)}, cut with git -C ${ROOT}/${q(r)} worktree add --no-checkout --detach ${treeOf(r, role)} ${stateOf(r)}${cone(r, role)}, then git -C ${treeOf(r, role)} reset --hard -q`).join('; ')}. Read only there, and remove each with git worktree remove before you end.`
    const cmds = (rs, role = '') => rs.map(r => `git -C ${treeOf(r, role)} ${rangeOf(r)}`).join('; ')
    const range = (rs, role = '') => `${landed ? `what ${n.id} landed on ${[...new Set(rs.map(refOf))].join(' and ')}` : `the whole diff of ${c.branch} from its base`}, in ${rs.length > 1 ? 'each repository it touched' : rs[0]}: ${cmds(rs, role)}.`
    const method = 'Method: the defect recipe in tm guide review, every question on every change; a review skill your harness has may run as well, never instead.'
    const record = end => `Findings: record each one with ${TM} finding add ${n.id} ${owner(n, c.token)} --blocking or --minor --at "<file>:<symbol>" --breaks "<what breaks>"; ${end}`
    if (again) {
      body = `Scope: judge only the findings ${TM} finding list ${n.id} shows with their answers, a failed landing's included. You read the whole diff of ${c.branch} from its base (${cmds(repos)}). Establish each closure by reading the fix, and open one that still holds again with ${TM} finding reopen ${n.id} <n> ${owner(n, c.token)}. Record nothing outside those findings.`
      body += `\n${cut(repos)}\n${record('with none, close with --clean.')}`
    } else if (landed && container && repos.length > 1) {
      // One reviewer per repository records findings and never closes; the seam reviewer sees them all and closes.
      for (const r of repos) {
        parts.push({
          repo: r,
          prompt: `${head(n, c, model, 'review', { closes: false })}\nRepository: ${r}\nScope: ${range([r])} This is a container review of one repository: read it as a whole, as it stands on its target.\n${cut([r])}\n${method}\n${record('with none, record nothing.')}`,
        })
      }
      body = `Scope: ${range(repos, '-seam')} This is the seam review: the repository reviewers recorded their findings with ${TM} finding add, listed by ${TM} finding list ${n.id}. Read what is true only between repositories: a producer and its consumer that do not agree, a field written on one side and never read on the other.\n${cut(repos, '-seam')}\n${method}\n${record('with none, close with --clean once no reviewer recorded one either.')}`
    } else {
      body = `Scope: ${range(repos)}${container ? ' This is a container review: read what is true only between its parts, as it stands on its target.' : ''}\n${cut(repos)}\n${method}\n${record('with none, close with --clean.')}`
    }
  } else {
    // An investigation reads the estate, so tm cuts it no worktree.
    // A container's step spans repositories, and tm cuts one worktree of its branch in each.
    const trees = Object.entries(c.worktrees || {})
    let where = c.action === 'investigate' ? '' : trees.length > 1 || (trees.length === 1 && n.kind !== 'task')
      ? `Worktrees, one per repository, each on branch ${c.branch}: ${trees.map(([r, p]) => `${r} at ${p}, based on ${refOf(r)}`).join('; ')}. Work only there, and never cd in a Bash command.`
      : `Worktree: ${c.worktree} — branch ${c.branch}, based on ${refOf(repos[0])}. Work only there, and never cd in a Bash command.`
    where += coneLines(c, r => (c.worktrees || {})[r] || c.worktree)
    body = c.action === 'fix'
      ? `${where}\nFindings: every one ${TM} finding list ${n.id} --open shows, a failed landing's included. Fix each one, commit on the branch, and answer each with ${TM} finding close ${n.id} <n> ${owner(n, c.token)} --commit <sha>, or ${TM} finding dispute ${n.id} <n> ${owner(n, c.token)} --evidence "<what was read>".`
      : where
    body += `\nReport: record one line per fact the code and the checks do not carry with ${TM} note add ${n.id} ${owner(n, c.token)} "<line>".`
  }
  const opts = { label: `${c.action}:${n.id}`, phase: WORK_PHASE[c.action], model, agentType: pickType(type, n.requires) }
  if (parts.length) {
    const reviewed = await Promise.all(parts.map(p => agent(p.prompt, { ...opts, label: `review:${n.id}:${p.repo}` })))
    reviewed.forEach((r, i) => trail.push(`review of ${parts[i].repo} on ${model}: ${r === null ? 'the agent died' : clip(r)}`))
    // A seam review over a repository nobody reviewed could close the step clean.
    const dead = parts.filter((p, i) => reviewed[i] === null).map(p => p.repo)
    if (dead.length) {
      await release(n, trail, `the reviewer of ${dead.join(', ')} died, so no seam review ran`, c.token)
      return read(n)
    }
  }
  const r = await agent(`${head(n, c, model, c.action)}\n${body}`, opts)
  trail.push(`${c.action} on ${model}: ${r === null ? 'the agent died' : clip(r)}`)
  let after = await read(n)
  // An agent that returns while its own background runs still go loses them, and the step with
  // them: one more agent on the same claim finishes the work instead of releasing it.
  if (r !== null && after && after.status === CLAIMED[c.action]) {
    const more = await agent(`${head(n, c, model, c.action)}\n${body}\nContinue: an agent on this claim returned with the step open, saying: ${clip(r)}\nWhatever it left running in the background ended with it. Read what it recorded with ${TM} task get ${n.id} --yaml, rerun in the foreground what it was waiting on, and close the step.`,
      { ...opts, label: `${c.action}-continue:${n.id}` })
    trail.push(`${c.action} continued on ${model}: ${more === null ? 'the agent died' : clip(more)}`)
    after = await read(n)
  }
  if (!after || after.status === CLAIMED[c.action]) await release(n, trail, `the ${c.action} step was left open`, c.token)
  return after
}

const resumes = j => Number(j['result.resumed'] || 0)

// tm parks the lease of a job stopped for an agent and refuses `tm job resume` to anyone a claim
// did not hand it to, so an agent is dispatched only on the claim that handed the job over; any
// other stop returns to run(), whose next claim is that hand-over.
async function land(n, c, trail, handed) {
  let id = c.job
  for (let poll = 0; poll < MAX_POLLS; poll++) {
    const j = await job(n, id, true)
    if (!j) return trail.push(`${c.action}: job ${id} status could not be read`)
    if (j.state === 'running') continue
    // A container lands one repository per job, each chained to the next under the same lease.
    if (j.state === 'succeeded' && j['result.next']) {
      trail.push(`${c.action}: ${id} succeeded; following ${clip(j['result.next'])}`)
      id = q(j['result.next'])
      handed = false
      continue
    }
    if (j.state !== 'needs_agent') return trail.push(`${c.action}: ${j.state}; tm job status ${id} for detail`)
    if (!handed || id !== c.job) return trail.push(`${c.action} stopped for an agent; the next claim hands it over`)
    handed = false
    const model = modelOf(c.model)
    const r = await agent(`${head(n, c, model, 'merge')}
Job: ${id}, a ${j.kind} of ${j.repo} onto ${j.target}, stopped at ${j.step}
Worktree: ${j.worktree} — the one tm built for this job. Work only there, and never cd in a Bash command.${coneLines(c, () => j.worktree)}
Output: ${TM} job status ${id} prints what stopped it.
When this node's own change is at fault, close with ${TM} job resume ${id} ${owner(n, c.token)} --own-defect "<the finding, one line>" instead.`,
      { label: `${c.action}-agent:${n.id}`, phase: 'Land agent', model, agentType: pickType(undefined, n.requires) })
    trail.push(`${c.action} agent: ${r === null ? 'died' : clip(r)}`)
    const k = await job(n, id, false)
    // A job resumed and stopped again is parked and counted by tm itself; releasing it too would
    // count the same stop twice and throw away the job the next agent takes over.
    if (k && k.state === 'needs_agent' && resumes(k) > resumes(j)) {
      return trail.push(`${c.action} stopped again after the agent resumed it; the next claim hands it over`)
    }
    if (!k || k.state === 'needs_agent') return release(n, trail, `the ${c.action} agent left the job stopped`, c.token)
  }
  trail.push(`${c.action}: job ${id} still running after ${MAX_POLLS} waits; a later tick picks it up`)
}

async function run(n) {
  const trail = []
  const end = status => ({ id: n.id, status, trail })
  // A run that returns before tm task start frees the reservation its discovery took.
  const skip = async status => (await unreserve([n.id], n.id), end(status))
  const s = await read(n)
  if (!s) return skip('unreadable')
  if (TERMINAL.has(s.status) || !s.next_action) return skip(s.status)
  if (s.next_action === 'merge' && HOLD_MERGE.has(n.id)) return trail.push('merge held by args.holdMerge'), skip(s.status)
  const c = await start(n, trail)
  if (!c) return end(s.status)
  if (c.action === 'blocked' && !c.job) return trail.push(`blocked: ${c.reason}`), end('blocked')
  // The claim holds a lease and a worktree from here on, so anything that throws releases it.
  try {
    if (c.action in CLAIMED) {
      const after = await work(n, c, s, trail)
      return end(after ? after.status : 'unreadable')
    }
    // A merge claim of a node already MERGING, and every sync claim, is a hand-over of a stopped job.
    const handed = c.action === 'sync' || (c.action === 'merge' && s.status === 'MERGING')
    await land(n, c.action === 'blocked' ? { ...c, action: 'sync' } : c, trail, handed)
    const after = await read(n)
    return end(after ? after.status : 'unreadable')
  } catch (e) {
    trail.push(`failed: ${clip(e && e.message)}`)
    await release(n, trail, 'its step threw', c.token)
    const after = await read(n)
    return end(after ? after.status : 'unreadable')
  }
}

phase('Discover')
const RUN = await runId()
if (!RUN) throw new Error('no run id could be read; nothing was discovered or claimed')
let plan = null
for (let i = 1; i <= 3 && !plan; i++) {
  plan = await discover(i, RUN)
  if (!plan) log(`discovery attempt ${i} failed its exit code or checksum`)
}
if (!plan) throw new Error('discovery failed three times; nothing was claimed')
// A run holds at most min(16, CPUs - 2) agents at once, so a batch past that sits queued and unclaimed.
if (A.maxBatch && plan.chosen.length > A.maxBatch) {
  const left = plan.chosen.slice(A.maxBatch).map(n => n.id)
  log(`maxBatch ${A.maxBatch}: left for the next run: ${left.join(', ')}`)
  await unreserve(left, 'maxBatch')
  plan.chosen = plan.chosen.slice(0, A.maxBatch)
}
plan.held.forEach(h => log(`held: ${h}`))
log(`wave: ${plan.chosen.map(n => `${n.id}@${n.action}/${n.model}`).join(', ') || 'nothing claimable'}; ${plan.waiting_for_slot} waiting for a slot`)

const results = await pipeline(plan.chosen, n => run(n))
return { results: results.filter(Boolean), held: plan.held, waitingForSlot: plan.waiting_for_slot }
