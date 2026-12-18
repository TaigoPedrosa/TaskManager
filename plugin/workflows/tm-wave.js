export const meta = {
  name: 'tm-wave',
  description: 'Choose claimable tm nodes, claim each one\'s next step, run it, and stop: tm task start names the step and its model, an agent does it and closes it, a merge runs as a tm job, and the next run claims the next step',
  whenToUse: 'One dispatcher run: tm guide dispatch lists its arguments and their defaults. session is required.',
  phases: [
    { title: 'Discover', detail: '`tm wave discover` chooses the batch', model: 'haiku' },
    { title: 'Claim', detail: 'tm task get and tm task start, and a release when a step is left open', model: 'haiku' },
    { title: 'Implement' },
    { title: 'Review' },
    { title: 'Fix' },
    { title: 'Merge', detail: 'tm job status until a merge or sync leaves running', model: 'haiku' },
    { title: 'Merge agent', detail: 'a merge or sync tm stopped for an agent' },
  ],
}

const A = args || {}
const SESSION = A.session
// Without one, tm task start cuts worktrees where the estate's worktree_dir config says, and a
// reviewer's trees go where treeDir() resolves that same key.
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
// The plugin and the tm it drives ship together: a run against another version could pass a flag
// the installed tm lacks, so the first op compares them. Kept equal to pyproject.toml's version.
const PLUGIN_VERSION = '0.3.32'
const SPECS = A.specs || []
// A hold on a merge is stored on the node, so discovery needs no list of ids from the caller.
if (A.holdMerge !== undefined) {
  throw new Error('args.holdMerge is no longer read: hold a merge with a decision that blocks it, tm decision block <decision-id> --merge --tasks <ids>')
}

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
// node id -> the rule files tm rules named for it, or null when they could not be read.
const RULE_FILES = new Map()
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
// after MAX_POLLS waits keeps running on its own and a later run picks it up.
const WAIT_SECONDS = 540
const MAX_POLLS = 8
// A node is claimed this many times in one run: its first claim, and one more after each sync that succeeded.
const MAX_CLAIMS = 3
// tm task start-result exits with the claim's own code once it has one, and with these two before.
const START_RUNNING = 4
const START_DEAD = 5
const TERMINAL = new Set(['DONE', 'DEFERRED', 'ABANDONED', 'SUPERSEDED'])
const CLAIMED = { implement: 'IMPLEMENTING', review: 'REVIEWING', fix: 'FIXING', investigate: 'INVESTIGATING' }
const ACTIONS = ['implement', 'review', 'fix', 'investigate', 'merge', 'sync']
const PHASE = { version: 'Discover', run: 'Discover', discover: 'Discover', unreserve: 'Claim', read: 'Claim', rules: 'Claim', start: 'Claim', release: 'Claim', job: 'Merge' }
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
const discoverCmd = (run, { only = [], limit = A.maxBatch } = {}) => [
  `${TM} wave discover --lines --reserve ${q(run)}`,
  ...SPECS.map(s => `--spec ${q(s)}`),
  `--session ${q(SESSION)}`,
  `--harness ${HARNESS}`,
  ...(limit ? [`--reserve-limit ${q(limit)}`] : []),
  ...(A.exclude || []).map(x => `--exclude ${q(x)}`),
  ...only.map(x => `--only ${q(x)}`),
].join(' ')

// Every held node prints an H line with all its waits, so the estate's held list grows without
// bound and a runner cannot copy it back byte-exact. The shell folds the H lines into one before
// the checksum, which keeps the relayed output to the chosen nodes however many are held.
const FOLD_HELD = `awk -v s=${q(SESSION)} '$1=="H"{h++;next}{print}END{if(h)print "H " h " nodes held; tm wave discover --lines --session " s " lists why"}'`
const foldedCheck = cmd =>
  `out=$(${cmd} 2>&1); rc=$?; out=$(printf '%s\\n' "$out" | ${FOLD_HELD}); printf '%s\\n' "$out"; printf '__CHECK '; printf '%s' "$out" | cksum; exit $rc`

async function discover(label, run, scope) {
  const r = await op('discover', label,
    foldedCheck(discoverCmd(run, scope)),
    CHECKED,
    { attempts: 1, valid: m => cksum(m[1]) === m[2] })
  if (!r) return null
  if (r.exit !== 0) {
    log(`discovery ${label} exited ${r.exit}: ${r.m[1].split('\n')[0]}`)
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

// A discovery whose relay failed took reservations the script never read. The shell chooses the
// run's nodes again under the same run id, which replaces them, and frees the ids it prints.
async function unreserveRun(run, scope) {
  const ids = `$(${discoverCmd(run, scope)} 2>/dev/null | awk '$1=="N"{print $2}')`
  const r = await op('unreserve', 'run', `ids=${ids}; [ -z "$ids" ] || ${TM} wave unreserve --session ${q(SESSION)} $ids >/dev/null 2>&1`, /^__EXIT:(\d+)\s*$/)
  if (!r || r.exit !== 0) log('unreserve of the failed discovery: tm refused or the runner failed; the reservations lapse in 600 s')
}

const agentName = n => `wf-${q(SESSION)}-${q(n.id)}`
// Every tick of a session claims a node under the same agent name, so the claim's token is what
// tells this claim's step apart from a later claim of the same node.
const owner = (n, token) => `--agent ${agentName(n)}${token ? ` --token ${q(token)}` : ''}`
const clip = v => String((typeof v === 'string' ? v : JSON.stringify(v)) ?? '').replace(/\s+/g, ' ').slice(0, 300)
// The harness's default agent reaches every connected tool, so a node needing a capability the
// preferred type is not known to serve goes to the default instead.
const pickType = (type, requires = []) => (requires.every(x => (CAPS[type] || []).includes(x)) ? type : undefined)

// Only these: run() and work() read status, next_action, outcome, merge and review_cycles off what this
// returns, and nothing else -- a node's sections and job logs are the bulk of the row.
const READ_FIELDS = 'status,next_action,outcome,merge,review_cycles'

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

// The repositories among `repos` where `branch` exists, read from the shared clones; null when
// the runner's output cannot be trusted.
async function branchIn(n, branch, repos) {
  const probe = repos.map(r => `git -C ${q(ROOT)}/${q(r)} rev-parse --verify -q refs/heads/${q(branch)} >/dev/null && echo ${q(r)}`)
  const r = await op('read', n.id, checked(`{ ${probe.join('; ')}; true; }`), CHECKED, { valid: m => cksum(m[1]) === m[2] })
  if (!r || r.exit !== 0) return null
  const named = r.m[1].split('\n').map(l => l.trim()).filter(Boolean)
  return named.every(r => repos.includes(r)) ? new Set(named) : null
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
// output was unreadable: a lease of this run's agent whose claim finished is the claim, and
// nothing else is released.
// A merge or sync claim needs the job it handed over, which a lease does not name, so it is not
// rebuilt and not released either, and neither is a node whose lease could not be read.
async function granted(n) {
  const r = await opJson('read', n.id, `${TM} task get ${q(n.id)} --json --fields lease`)
  if (!r || r.exit !== 0 || !r.data) return { held: true }
  const l = r.data.lease
  if (!l || l.agent_id !== agentName(n)) return null
  if (!(l.action in CLAIMED)) return { held: true }
  // Releasing would let the next claim clear a cut whose tm task start may still be running.
  if (!l.claim_ready_at) return { held: true }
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
    sparse: l.sparse || {},
    ranges: l.ranges || {},
    job: null,
    codegraph: [],
  }
}

// The cone each sparse repository's tree holds, and how an agent widens it.
const coneLines = (c, treeOf) => Object.entries(c.sparse || {}).map(([r, dirs]) =>
  `\nSparse checkout in ${q(r)}: ${dirs.length ? dirs.map(q).join(', ') : 'only the files at its root'}. Before reading or writing a path outside it, run git -C ${treeOf(r)} sparse-checkout add <dir>; resolve a conflict outside it with git add --sparse <path>.`).join('')

// The directory a reviewer's trees are cut in: the worktree_dir config, joined to the tm root when
// relative, as an absolute path. Null when either read fails.
let treeDirOf = null
function treeDir() {
  treeDirOf ??= (async () => {
    if (WT) return WT
    const r = await op('read', 'worktree-dir',
      checked(`{ ${TM} config get worktree_dir && { cd ${q(ROOT)} && pwd; }; }`), CHECKED,
      { valid: m => cksum(m[1]) === m[2] })
    const [dir, root] = r && r.exit === 0 ? r.m[1].split('\n').map(l => l.trim()).filter(Boolean) : []
    if (!dir || !root) return null
    return q(dir.startsWith('/') ? dir : `${root}/${dir}`)
  })()
  return treeDirOf
}

// A claim is a write, so its launch is never retried. It runs in a process of its own that writes
// its result to a file, so the runner's 600 s ceiling ends a wait for it and never the claim.
async function start(n, trail) {
  const launched = await op('start', n.id,
    checked(`${TM} task start ${q(n.id)} --agent ${agentName(n)} --session ${q(SESSION)}${WT ? ` --worktree-dir ${q(WT)}` : ''} --harness ${HARNESS} --json --detach`),
    CHECKED,
    { attempts: 1, once: true, valid: m => cksum(m[1]) === m[2] })
  if (!launched) return unread(n, trail)
  if (launched.exit !== 0) {
    trail.push(`claim refused: ${clip(launched.m[1])}`)
    return null
  }
  const file = launched.m[1].trim()
  if (!SAFE.test(file)) return unread(n, trail)
  for (let poll = 0; poll < MAX_POLLS; poll++) {
    const r = await opJson('start', n.id, `${TM} task start-result ${file} --wait ${WAIT_SECONDS}`, { long: true })
    if (!r) return unread(n, trail)
    if (r.exit === START_RUNNING) continue
    if (r.exit === START_DEAD) return abandoned(n, trail)
    return claimOf(n, r, trail)
  }
  // The claim's own process ends it, and the lease holds the node until then.
  trail.push(`its claim still runs after ${MAX_POLLS} waits; its result lands in ${file}`)
  return null
}

// The claim's result could not be read: the lease it holds, if one is this agent's and its claim
// finished, is the claim.
async function unread(n, trail) {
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

// The claim's process is gone with no result, so nothing is cutting its worktree: the lease is
// released under its own token and the node's next claim removes what the checkout left.
async function abandoned(n, trail) {
  const r = await opJson('read', n.id, `${TM} task get ${q(n.id)} --json --fields lease`)
  const l = r && r.exit === 0 && r.data && r.data.lease
  if (l && l.agent_id === agentName(n)) await release(n, trail, 'its claim process died before writing a result', l.token)
  else trail.push('its claim process died before writing a result; no lease of this agent could be read')
  await unreserve([n.id], n.id)
  return null
}

async function claimOf(n, r, trail) {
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

// Only these: merge() reads state, kind, repo, target, step and worktree off what this returns,
// and from result only next and resumed -- a stopped job's own summary is the bulk of its row, and
// the merge agent reads that itself with `tm job status`.
const JOB_FIELDS = 'state,kind,repo,target,step,worktree,result.next,result.resumed'

async function job(n, id, wait) {
  const r = await opJson('job', n.id,
    `${TM} job status ${q(id)}${wait ? ` --wait ${WAIT_SECONDS}` : ''} --fields ${JOB_FIELDS}`, { long: wait })
  return r && r.exit === 0 && r.data && typeof r.data.state === 'string' ? r.data : null
}

// --agent and --token name the lease this claim took, so tm refuses the close once it is gone.
const close = (n, c, again = false) => ({
  implement: `${TM} task complete ${n.id} ${owner(n, c.token)}`,
  fix: `${TM} task complete ${n.id} ${owner(n, c.token)}`,
  investigate: `${TM} task complete ${n.id} ${owner(n, c.token)}`,
  review: again
    ? `${TM} task review ${n.id} ${owner(n, c.token)} --approve or --reject (tm refuses either until you reopened a finding since the claim, or --clean when none still holds)`
    : `${TM} task review ${n.id} ${owner(n, c.token)} --approve or --reject (tm refuses either until you recorded a finding with ${TM} finding add since the claim, or --clean when there is none)`,
  merge: `${TM} job resume ${c.job} ${owner(n, c.token)}`,
  sync: `${TM} job resume ${c.job} ${owner(n, c.token)}`,
})[c.action]

// What the claim printed beyond the step: the agent never reads the claim itself, so the prompt
// carries each field a guide says the claim shows. The owner's note stays whole, quoted.
const claimLines = (c, review, again) => {
  if (!(c.action in CLAIMED)) return ''
  const quote = text => String(text).split('\n').map(l => `    > ${l}`).join('\n')
  const decisions = (c.decisions || []).map(d =>
    `\n- ${d.id} (${d.stage}): ${d.question} Chosen ${d.option}: ${d.label}.${d.note ? `\n${quote(d.note)}` : ''}`).join('')
  const uncommitted = review ? [] : Object.entries(c.uncommitted || {}).map(([repo, paths]) => `\nuncommitted: in ${repo}, ${paths.join(', ')}`)
  const ruled = review ? (c.ruled || []).map(r => `\nruled: finding ${r.number} ${r.ruling} by ${r.ruled_by}`) : []
  const answered = again && c.answered_since_verdict ? `\nanswered_since_verdict: ${c.answered_since_verdict.join(', ') || 'none'}` : ''
  return `${uncommitted.join('')}${decisions ? `\ndecisions:${decisions}` : ''}${ruled.join('')}${answered}`
}

// A reviewer reads code only: it gets no brief line, no section rules and no notes, and `closes`
// says whether it ends the step or leaves that to the seam reviewer.
const head = (n, c, model, role, { closes = true, again = false, lists = false } = {}) => {
  const review = role === 'review'
  const landing = Boolean(c.job)
  const repo = (c.repos || n.repos || [])[0]
  const preamble = PREAMBLE[repo] ?? PREAMBLE.default ?? ''
  const files = RULE_FILES.get(n.id)
  const rules = !RULES_DIR
    ? ''
    : !files
      ? `\nRules: read every file in ${RULES_DIR} yourself before your first edit or probe; path-scoped rules do not load in a worktree.`
      : files.length
        ? `\nRules: read ${files.join(', ')} yourself before your first edit or probe; path-scoped rules do not load in a worktree.`
        : ''
  // `{task}` in a lane becomes this node's id, so a runner that tags its jobs can name them after it.
  const lane = (GATE_LANE[repo] ?? GATE_LANE.default ?? '').replaceAll('{task}', n.id)
  const gate = lane ? `\nGate lane, where every suite, build or gate you run goes: ${lane}` : ''
  const requires = n.requires || []
  const needs = requires.length ? `\nRequires: ${requires.join(', ')}; load the tools that provide it with ToolSearch before the first step that needs them.` : ''
  // Implement and fix claims print these for their worktree, a review claim for the commit under review; tm's own wording reaches the agent.
  const codegraph = (c.codegraph || []).map(line => `\ncodegraph: ${line}`).join('')
  const claim = claimLines(c, review, again)
  const leave = `${TM} task release ${n.id} ${owner(n, c.token)} --blocked`
  // An investigation that releases on an edge or a condition ends spent with the node FAILED and no
  // resume point, so only the owner's decision is offered there.
  const blocked = !closes ? ''
    : c.action === 'investigate'
      ? `, or, when only the owner can answer, with ${leave} --decision "<question>" --option "a|Investigate it again|why|investigate" --option "b|Put it back with the answer as its note|why|reopen" --recommend b`
      : c.job
        ? `, or, when what stopped the job still stands and is not yours to remove, with ${leave} naming the decision or condition its node waits on`
        : c.action in CLAIMED
          ? `, or, when something outside this step must happen first, with ${leave} naming the edge, decision or condition it waits on`
          : ''
  // Every agent of a session shares one scratchpad; a script one writes at its top level is
  // overwritten by the next agent that picks the same name.
  const guide = landing
    ? `Read tm guide merge and follow it.`
    : role === 'fix'
      ? `Read tm guide fix and follow it: only the claim command of its section 1 is done.`
      : `Read tm guide ${role} and follow it from the step after its claim.`
  const waitEnd = landing ? 'resume or release the job' : closes ? 'close the step' : 'end your turn'
  const beat = `${landing ? 'A resumed job is tm\'s own process and keeps its lease itself, so you never wait on it. Run' : 'Run'} every build, gate or test as ${TM} task heartbeat ${n.id} ${owner(n, c.token)} -- <command>: it keeps the lease alive until the command exits, and exits with its code. A wait past ten minutes runs as ${TM} task heartbeat ${n.id} ${owner(n, c.token)} --detach -- <command>, which prints a job id to read with ${TM} job status <job> --wait <seconds>.`
  const scratch = `${n.id}-${c.action}${c.token ? `-${c.token}` : ''}/`
  const closing = closes
    ? landing
      ? `End the step with ${close(n, c)}, plain, or with --own-defect, or --push --tip-failing <ids> --base-failing <ids>, where tm guide merge says so${blocked}.`
      : `Close the step with ${close(n, c, again)}${blocked}.`
    : `You do not close the step: the seam reviewer does, after every repository's reviewer has recorded its findings.`
  const reads = review
    ? `\nIsolation: judge the code as it stands. Read neither the node's brief, its notes, the spec, the design nor the plan; run no tm command but ${TM} guide review, ${TM} ${again ? '' : 'finding add, '}finding list, finding reopen, task get, ${lists ? 'task list, plan list, ' : ''}decision get, job status and task heartbeat${closes ? `, and the one that closes the step` : ''}.${codegraph}`
    : c.action === 'sync'
      ? `\nBrief: tm render ${n.id} --view subagent, the node whose claim needed this sync; neither side of the merge is its work.${codegraph}`
      : `\nBrief: tm render ${n.id} --view subagent${codegraph}`
  const sections = review || c.action === 'fix'
    ? ''
    : landing
      ? `\nSections: before any tm section set, tm section get the same key. Append an entry with ${TM} section append ${n.id}:merge ${owner(n, c.token)} --file <path> before the resume or the release.`
      : `\nSections: before any tm section set, tm section get the same key. Append an entry to :merge; rewrite any other section whole, in the present tense, with every sentence it overrides gone.`
  return `${preamble ? preamble + '\n' : ''}tm-task: ${n.id}
Model: ${model}
The tm-wave workflow claimed this ${c.action} step for you: never run tm task start, and never claim or release any other node. ${guide} ${closing}${reads}${claim}${rules}${gate}${needs}${sections}
Waiting: never end your turn while a command you started in the background still runs; wait for it in the foreground, or with Monitor past 10 minutes, read its result, then ${waitEnd}. ${beat}
Scratch files: write every script, log and temporary file under ${scratch} in your scratchpad directory (your temp directory if you have none), never at its top level; other agents share it, so never read, overwrite or delete anything outside that folder.`
}

// The reviewer is told to remove its own trees, and an agent that dies or runs out of turns leaves
// them, so the workflow removes whatever it named once the step ends, closed or not.
async function work(n, c, s, trail) {
  const trees = new Map()
  try {
    return await workIn(n, c, s, trail, trees)
  } finally {
    await Promise.all([...trees].map(async ([path, repo]) => {
      const r = await op('release', n.id, `git -C ${q(ROOT)}/${q(repo)} worktree remove --force ${q(path)} >/dev/null 2>&1; test ! -e ${q(path)}`, /^__EXIT:(\d+)\s*$/)
      if (!r || r.exit !== 0) trail.push(`the review worktree ${path} could not be removed`)
    }))
  }
}

async function workIn(n, c, s, trail, trees) {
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
  // A review claimed with `ranges` reads only the merge of each sync an agent resolved after the
  // approve. One claimed from FIXED re-reviews a fix, never widening past the open findings,
  // unless it is a container's first review: a merge's fix left it with none.
  const resync = c.action === 'review' && Object.keys(c.ranges || {}).length > 0
  const again = !resync && c.action === 'review' && s.status === 'FIXED' && (n.kind === 'task' || s.review_cycles !== 0)
  const parts = []
  if (c.action === 'review') {
    const container = n.kind !== 'task'
    type = REVIEWER[again ? 'rereview' : container ? 'container' : 'task']
    const wtDir = await treeDir()
    if (!wtDir) {
      await release(n, trail, 'the worktree directory could not be read', c.token)
      return read(n)
    }
    // The claim's token keeps a worktree an earlier claim's dead reviewer left behind from taking
    // the path; every reviewer of this claim shares the token, so the seam reviewer's role keeps
    // a repository reviewer's leftover from taking its path.
    const tag = c.token ? `-${q(c.token)}` : ''
    const treeOf = (r, role) => {
      const path = `${wtDir}/${q(r)}-${n.id}-review${role}${tag}`
      trees.set(path, r)
      return path
    }
    // A container's review reads every repository it touched, and its branch is absent where its
    // children merged straight onto the target: there the target is checked out, and what they
    // merged is read through each merge of a node under it, against its first parent. A grep
    // names no revision, so a merge that is not there prints nothing rather than failing.
    const held = container ? await branchIn(n, c.branch, repos) : new Set(repos)
    const family = held && repos.every(r => held.has(r)) ? [] : held && await lineage(n)
    if (!held || !family) {
      await release(n, trail, held ? 'the nodes under it could not be read' : `the repositories holding ${c.branch} could not be read`, c.token)
      return read(n)
    }
    const stateOf = r => (held.has(r) ? q(c.branch) : refOf(r))
    const rangeOf = r => held.has(r)
      ? `diff ${q(refOf(r))}...HEAD`
      : `log -p --diff-merges=first-parent -E --grep '^merge[(](${family.map(literal).join('|')})[)]: (land [^ ]+ on|merge [^ ]+ into) ${literal(baseOf(r))}$' HEAD --`
    const sparse = c.sparse || {}
    const cone = (r, role) => sparse[r] ? `, then git -C ${treeOf(r, role)} sparse-checkout set --cone -- ${sparse[r].map(q).join(' ')}` : ''
    const cut = (rs, role = '') => `Worktree${rs.length > 1 ? 's' : ''}, detached at the state under review: ${rs.map(r => `${r} at ${treeOf(r, role)}, cut with git -C ${ROOT}/${q(r)} worktree add --no-checkout --detach ${treeOf(r, role)} ${stateOf(r)}${cone(r, role)}, then git -C ${treeOf(r, role)} reset --hard -q`).join('; ')}. Read only there, and remove each with git worktree remove before you end.`
    const cmds = (rs, role = '') => rs.map(r => `git -C ${treeOf(r, role)} ${rangeOf(r)}`).join('; ')
    const absent = rs => rs.filter(r => !held.has(r))
    const range = (rs, role = '') => `${[
      ...(absent(rs).length < rs.length ? [`the whole diff of ${c.branch} from its base`] : []),
      ...(absent(rs).length ? [`what the nodes under ${n.id} merged straight onto ${[...new Set(absent(rs).map(refOf))].join(' and ')}, where ${c.branch} is absent`] : []),
    ].join(', and ')}, in ${rs.length > 1 ? 'each repository it touched' : rs[0]}: ${cmds(rs, role)}.`
    const method = 'Method: the defect recipe in tm guide review, every question on every change; a review skill your harness has may run as well, never instead.'
    const seamMethod = 'Method: the defect recipe in tm guide review, asked of what is true only between the repositories; a review skill your harness has may run as well, never instead.'
    const record = end => `Findings: record each one with ${TM} finding add ${n.id} ${owner(n, c.token)} --blocking or --minor --at "<file>:<symbol>" --breaks "<what breaks>"; ${end}`
    const askOwner = 'A question the code cannot answer is not a finding: name it in your reply.'
    if (resync) {
      // Each range is `<sha>^!`, the commit alone; quoted, since `^` is a glob in some shells.
      const merges = repos.flatMap(r => (c.ranges[r] || []).map(m => `git -C ${treeOf(r, '')} log -p --remerge-diff '${q(m.replace(/\^!$/, ''))}^!'`))
      body = `Scope: only the merge commit of each sync an agent resolved on ${c.branch} after its approve, whose remerge diff shows what the resolution changed: ${merges.join('; ')}. The rest of the branch had its review.\n${cut(repos)}\n${method}\n${record('with none, close with --clean.')}`
    } else if (again) {
      body = `Scope: judge only the findings ${TM} finding list ${n.id} shows with their answers, a failed landing's included. You read the whole diff of ${c.branch} from its base (${cmds(repos)}). Establish each closure by reading the fix, and open one that still holds again with ${TM} finding reopen ${n.id} <n> ${owner(n, c.token)}. Record no finding of your own; with none still holding, close with --clean.`
      body += `\n${cut(repos)}`
    } else if (container && repos.length > 1) {
      // One reviewer per repository records findings and never closes; the seam reviewer sees them all and closes.
      for (const r of repos) {
        parts.push({
          repo: r,
          prompt: `${head(n, c, model, 'review', { closes: false, lists: true })}\nRepository: ${r}\nScope: ${range([r])} This is a container review of one repository: read it as a whole, as its merge will put it on its target.\n${cut([r])}\n${method}\n${record('with none, record nothing.')}\n${askOwner} Never release the step: the seam reviewer shares its lease and raises it.`,
        })
      }
      body = `Scope: ${range(repos, '-seam')} This is the seam review: the repository reviewers recorded their findings with ${TM} finding add, listed by ${TM} finding list ${n.id}. Read what is true only between repositories: a producer and its consumer that do not agree, a field written on one side and never read on the other.\n${cut(repos, '-seam')}\n${seamMethod}\n${record('with none, close with --clean once no reviewer recorded one either.')}`
    } else {
      body = `Scope: ${range(repos)}${container ? ' This is a container review: read every part whole, as its merge will put it on its target, and what is true between its parts as well.' : ''}\n${cut(repos)}\n${method}\n${record('with none, close with --clean.')}`
    }
  } else {
    // An investigation reads the estate, so tm cuts it no worktree.
    // A container's step spans repositories, and tm cuts one worktree of its branch in each.
    const trees = Object.entries(c.worktrees || {})
    let where = c.action === 'investigate' ? '' : trees.length > 1 || (trees.length === 1 && n.kind !== 'task')
      ? `Worktrees, one per repository, each on branch ${c.branch}: ${trees.map(([r, p]) => `${r} at ${p}, based on ${refOf(r)}`).join('; ')}. Work only there, and never cd in a Bash command: run git as git -C <worktree> and give every other command the worktree's absolute paths.`
      : `Worktree: ${c.worktree} — branch ${c.branch}, based on ${refOf(repos[0])}. Work only there, and never cd in a Bash command: run git as git -C <worktree> and give every other command the worktree's absolute paths.`
    where += coneLines(c, r => (c.worktrees || {})[r] || c.worktree)
    body = c.action === 'fix'
      ? `${where}\nFindings: every one ${TM} finding list ${n.id} --open --yaml shows, a failed landing's included. Fix each one, commit on the branch, and answer each with ${TM} finding close ${n.id} <n> ${owner(n, c.token)} --commit <sha>, or ${TM} finding dispute ${n.id} <n> ${owner(n, c.token)} --evidence "<what was read or run>".`
      : where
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
    // A repository reviewer never releases, so a question it names reaches the owner only through the seam reviewer's prompt.
    body += `\nRepository reviewers' replies, which may name a question the code cannot answer; release the step with it as a decision, as tm guide review says:\n${reviewed.map((x, i) => `- ${parts[i].repo}: ${clip(x)}`).join('\n')}`
  }
  const headOf = () => head(n, c, model, c.action, { again, lists: n.kind !== 'task' })
  const r = await agent(`${headOf()}\n${body}`, opts)
  trail.push(`${c.action} on ${model}: ${r === null ? 'the agent died' : clip(r)}`)
  let after = await read(n)
  // An agent that returns while its own background runs still go loses them, and the step with
  // them: one more agent on the same claim finishes the work instead of releasing it.
  if (r !== null && after && after.status === CLAIMED[c.action]) {
    const recorded = c.action === 'review' ? `${TM} finding list ${n.id} --yaml` : `${TM} task get ${n.id} --yaml`
    const more = await agent(`${headOf()}\n${body}\nContinue: an agent on this claim returned with the step open, saying: ${clip(r)}\nWhatever it left running in the background ended with it. Read what it recorded with ${recorded}, rerun in the foreground what it was waiting on, and close the step.`,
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
// other stop returns to run(), whose next claim is that hand-over. It returns the last state of the
// job it read, or null when none could be read.
async function merge(n, c, trail, handed) {
  let id = c.job
  for (let poll = 0; poll < MAX_POLLS; poll++) {
    const j = await job(n, id, true)
    if (!j) return trail.push(`${c.action}: job ${id} status could not be read`), null
    if (j.state === 'running') continue
    // A container lands one repository per job, each chained to the next under the same lease.
    if (j.state === 'succeeded' && j['result.next']) {
      trail.push(`${c.action}: ${id} succeeded; following ${clip(j['result.next'])}`)
      id = q(j['result.next'])
      handed = false
      continue
    }
    if (j.state !== 'needs_agent') return trail.push(`${c.action}: ${j.state}; tm job status ${id} for detail`), j.state
    if (!handed || id !== c.job) return trail.push(`${c.action} stopped for an agent; the next claim hands it over`), j.state
    handed = false
    const model = modelOf(c.model)
    const r = await agent(`${head(n, c, model, 'merge')}
Job: ${id}, a ${j.kind} of ${j.repo} onto ${j.target}, stopped at ${j.step}
Worktree: ${j.worktree} — the one tm built for this job. Work only there, and never cd in a Bash command.${coneLines(c, () => j.worktree)}
Output: ${TM} job status ${id} prints what stopped it.
${j.kind === 'merge' ? `When the merge fails what the target does not, close with ${TM} job resume ${id} ${owner(n, c.token)} --own-defect "<finding>" instead, the finding naming the failing test or verification, its command, result.base_sha and the path of the job's log.` : ''}`,
      { label: `${c.action}-agent:${n.id}`, phase: 'Merge agent', model, agentType: pickType(undefined, n.requires) })
    trail.push(`${c.action} agent: ${r === null ? 'died' : clip(r)}`)
    const k = await job(n, id, false)
    // A job resumed and stopped again is parked and counted by tm itself; releasing it too would
    // count the same stop twice and throw away the job the next agent takes over.
    if (k && k.state === 'needs_agent' && resumes(k) > resumes(j)) {
      return trail.push(`${c.action} stopped again after the agent resumed it; the next claim hands it over`), k.state
    }
    if (!k || k.state === 'needs_agent') {
      await release(n, trail, `the ${c.action} agent left the job stopped`, c.token)
      return 'needs_agent'
    }
  }
  trail.push(`${c.action}: job ${id} still running after ${MAX_POLLS} waits; a later run picks it up`)
  return 'running'
}

// The rule files whose `paths:` globs match the node's declared files, and the unscoped ones.
async function ruleFiles(n) {
  const r = await op('rules', n.id, checked(`${TM} rules ${q(n.id)} --dir ${q(RULES_DIR)}`), CHECKED, { valid: m => cksum(m[1]) === m[2] })
  return r && r.exit === 0 ? r.m[1].split('\n').filter(Boolean) : null
}

// The node's own discovery, under a run id minted for it: a discovery under the run's id would
// replace the run's other reservations. Returns whether discovery chose the node.
async function reclaimable(n, trail) {
  const run = await runId()
  const scope = { only: [n.id], limit: 1 }
  const plan = run && await discover(`reclaim-${n.id}`, run, scope)
  if (!plan) {
    if (run) await unreserveRun(run, scope)
    trail.push('its sync succeeded; discovery could not be read, so the next run claims it')
    return false
  }
  if (!plan.chosen.some(c => c.id === n.id)) {
    trail.push('its sync succeeded; discovery chose it no step, so the next run claims it')
    return false
  }
  return true
}

async function run(n) {
  const trail = []
  const end = status => ({ id: n.id, status, trail })
  // A run that returns before tm task start frees the reservation its discovery took.
  const skip = async status => (await unreserve([n.id], n.id), end(status))
  let s = await read(n)
  if (!s) return skip('unreadable')
  if (TERMINAL.has(s.status) || !s.next_action) return skip(s.status)
  for (let claims = 1; ; claims++) {
    const c = await start(n, trail)
    if (!c) return end(s.status)
    if (c.action === 'blocked' && !c.job) return trail.push(`blocked: ${c.reason}`), end('blocked')
    // The claim holds a lease and a worktree from here on, so anything that throws releases it.
    try {
      if (RULES_DIR) RULE_FILES.set(n.id, await ruleFiles(n))
      if (c.action in CLAIMED) {
        const after = await work(n, c, s, trail)
        return end(after ? after.status : 'unreadable')
      }
      // A merge claim of a node already MERGING, and every sync claim, is a hand-over of a stopped job.
      const handed = c.action === 'sync' || (c.action === 'merge' && s.status === 'MERGING')
      const state = await merge(n, c.action === 'blocked' ? { ...c, action: 'sync' } : c, trail, handed)
      const after = await read(n)
      if (c.action !== 'blocked' || state !== 'succeeded') return end(after ? after.status : 'unreadable')
      if (claims >= MAX_CLAIMS) {
        trail.push(`claimed ${claims} times in this run; the next run claims it`)
        return end(after ? after.status : 'unreadable')
      }
      if (!after || TERMINAL.has(after.status) || !after.next_action || !await reclaimable(n, trail)) {
        return end(after ? after.status : 'unreadable')
      }
      s = after
    } catch (e) {
      trail.push(`failed: ${clip(e && e.message)}`)
      await release(n, trail, 'its step threw', c.token)
      const after = await read(n)
      return end(after ? after.status : 'unreadable')
    }
  }
}

phase('Discover')
const ver = await op('version', 'tm', checked(`${TM} --version`), CHECKED, { valid: m => cksum(m[1]) === m[2] })
const installed = ver && ver.exit === 0 ? ver.m[1].match(/\d+\.\d+\.\d+\S*/) : null
if (!installed) throw new Error(`${TM} --version could not be read; the plugin is ${PLUGIN_VERSION}; nothing was discovered or claimed`)
if (installed[0] !== PLUGIN_VERSION) {
  throw new Error(`tm-wave ${PLUGIN_VERSION} cannot drive tm ${installed[0]}: update the plugin and tm to one version; nothing was discovered or claimed`)
}
const RUN = await runId()
if (!RUN) throw new Error('no run id could be read; nothing was discovered or claimed')
let plan = null
for (let i = 1; i <= 3 && !plan; i++) {
  plan = await discover(`attempt-${i}`, RUN)
  if (!plan) log(`discovery attempt ${i} failed its exit code or checksum`)
}
if (!plan) {
  await unreserveRun(RUN)
  throw new Error('discovery failed three times; nothing was claimed')
}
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
