// Pure derivations over the estate document. Every function takes the document last and reads
// `store.estate` only when it is left out, so a test needs no store.
const MDL_STEPS = ['implement', 'review', 'fix', 'merge'];
const MDL_RUNNING = ['implement', 'review', 'fix', 'merge', 'investigate', 'wait-merge'];

// The store patches the document in place, so nothing here caches on it. `E.runs` arrives ordered
// by start, and a node's runs never overlap: a new claim closes the one before it.
const mdlRun = (r) => ({ ...r, s: Date.parse(r.start), e: r.end ? Date.parse(r.end) : null });

// The one table of landing keys: a phase's step, a part's name, a wall segment, a job state, a node
// kind and the stat labels. `[label, colour]` for steps and segments, `[label, role]` for parts (a
// role is what the landing sums), `[class, icon, label, colour]` for states, `[icon, label]` for kinds.
// A key it lacks reads as itself, so a renamed step shows as its new key until it is added here.
const LANDK = {
  steps: {
    'merge-ref': ['Merge tree', 'var(--p-start)'],
    checks: ['Checks', 'var(--p-gate)'],
    merge: ['Merge', 'var(--p-push)'],
    parked: ['Parked', 'var(--p-parked)'],
  },
  parts: {
    gate_tip: ['Gate tip', 'gate'],
    gate_base: ['Gate base', 'gate'],
    gate_rerun: ['Gate rerun', 'gate'],
    verify: ['Checks', null],
    lock_wait: ['Lock wait', 'lock'],
    push: ['Push', null],
    after_merge: ['After merge', null],
  },
  segs: { tasks: ['Tasks', 'var(--s-tasks)'], 'merge-job': ['Merge job', 'var(--s-merge-job)'] },
  states: {
    succeeded: ['done', 'plane-landing', 'succeeded', 'var(--done)'],
    own_defect: ['failed', 'octagon-x', 'own defect', 'var(--red)'],
    expired: ['held', 'timer-off', 'expired', 'var(--held)'],
    needs_agent: ['waiting', 'circle-pause', 'parked', 'var(--needs)'],
    running: ['running', 'play', 'running', 'var(--blue)'],
    condition_unmet: ['blocked', 'lock', 'condition unmet', 'var(--grey)'],
  },
  kinds: { task: ['box', 'Tasks'], plan: ['list-tree', 'Plans'], spec: ['file-text', 'Specs'] },
  lab: { merged: 'Merged', time: 'Merge time', count: 'Merges', slow: 'Slowest merges', rows: 'Slowest checks', wall: 'Wall time', active: 'Active', gate: 'Gate', lock: 'Lock', parked: 'Parked' },
};
// A run that ended in a merge, in the ledger's wording since the rename and before it.
const mdlMerged = (outcome) => outcome === 'merged';
const lkStep = (k) => LANDK.steps[k] || [k, 'var(--grey)'];
const lkPart = (name) => LANDK.parts[name] || [name, null];
const lkState = (st) => LANDK.states[st] || ['pending', 'circle', st, 'var(--grey)'];
const lkSeg = (k) => LANDK.segs[k] || [STEP_LABEL[k] || k, `var(--s-${k})`];

// One landing's time, with the definitions `Job` carries in `core/models/runtime.py`: `active` is
// the phases' durations (an open one counts to `now` while the job runs), `parked` the stretch after
// each phase that stopped for an agent, `gate` and `lock` the seconds of the parts with that role. A
// landing with no phases holds none of them, so each is null, never 0. Times are ms. `j` is an entry
// of the estate's `merges`, or a job of a body's `jobs`, whose `rows` are absent.
function mdlLanding(j, now) {
  const phases = (j.phases || []).map((p) => ({
    k: p.step,
    s: Date.parse(p.started_at),
    e: p.ended_at ? Date.parse(p.ended_at) : null,
    outcome: p.outcome,
    parts: p.parts.map((q) => ({ name: q.name, s: Date.parse(q.started_at), ms: q.seconds === null ? null : q.seconds * 1000, ok: q.ok, timedOut: q.timed_out, served: q.served, lock: q.lock })),
  }));
  const ended = j.ended_at ? Date.parse(j.ended_at) : null;
  const role = (r) => {
    const held = phases.flatMap((p) => p.parts).filter((q) => lkPart(q.name)[1] === r);
    return held.length ? held.reduce((n, q) => n + (q.ms || 0), 0) : null;
  };
  let active = null;
  let parked = null;
  if (phases.length) {
    active = 0;
    parked = 0;
    phases.forEach((p, i) => {
      const end = p.e === null && j.state === 'running' ? now : p.e;
      if (end !== null) active += end - p.s;
      if (p.outcome !== 'needs_agent' || p.e === null) return;
      const next = i + 1 < phases.length ? phases[i + 1].s : ended !== null ? ended : j.state === 'needs_agent' ? now : null;
      if (next !== null) parked += next - p.e;
    });
  }
  return { id: j.id, node: j.node, state: j.state, s: j.started_at ? Date.parse(j.started_at) : null, e: ended, active, parked, gate: role('gate'), lock: role('lock'), phases, rows: j.rows || [] };
}

function mdlDay(t) {
  const d = new Date(t);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

function runsOf(id, E = store.estate) {
  return E.runs.filter((r) => r.node === id).map(mdlRun);
}

const EXITED = ['DEFERRED', 'ABANDONED', 'SUPERSEDED'];

function tasksOf(id, E = store.estate) {
  const n = E.nodes[id];
  if (n.kind === 'task') return [n];
  return n.children.flatMap((c) => tasksOf(c, E)).filter((t) => !EXITED.includes(t.status));
}

function ancestors(id, E = store.estate) {
  const a = [];
  let n = E.nodes[id];
  while (n.parent) {
    a.unshift(n.parent);
    n = E.nodes[n.parent];
  }
  return a;
}

function specOf(id, E = store.estate) {
  return ancestors(id, E)[0] || id;
}

const isDone = (t) => t.status === 'DONE';

const END_STATE = { DONE: 'done', ABANDONED: 'abandoned', SUPERSEDED: 'superseded', DEFERRED: 'deferred' };

// The statuses the archive takes a spec in (engine/archive.py FINISHED).
const FINISHED_SPECS = ['DONE', 'ABANDONED', 'SUPERSEDED'];
const specFinished = (n) => FINISHED_SPECS.includes(n.status);

// A merge hold holds only its own node, and only once that node's next step is its merge: a
// merge to claim, or a parked merge job, which the server shows as awaiting a decision.
function mergeNext(n) {
  if (!n) return false;
  if (n.status === 'MERGING') return n.state === 'AWAITING_DECISION';
  return n.sched.find((x) => x[2] === 'planned')?.[1] === 'merge';
}

function openDecsFor(id, E = store.estate) {
  const up = ancestors(id, E);
  const holds = (d, h) => (d.merge || []).includes(h) ? h === id && mergeNext(E.nodes[id]) : h === id || up.includes(h);
  return E.decisions.filter((d) => d.state === 'open' && d.holds.some((h) => holds(d, h)));
}

// A superseded dependency is met, as the store's `satisfied` takes it.
const mdlDepsMet = (t, E) => t.deps.every((d) => tasksOf(d, E).every((x) => isDone(x) || x.status === 'SUPERSEDED'));

function taskState(t, E = store.estate) {
  if (END_STATE[t.status]) return END_STATE[t.status];
  if (t.status === 'FAILED') {
    const step = t.sched.find((x) => x[1] === 'investigate' && x[2] !== 'done');
    if (!step) return 'failed';
    return step[2] === 'running' ? 'investigate' : 'queued-investigate';
  }
  if (openDecsFor(t.id, E).length) return 'waiting';
  const live = runsOf(t.id, E).find((r) => r.e === null);
  if (live) return live.outcome === 'held' ? 'held' : live.step;
  if (stuckSched(t)) return 'stuck';
  const next = t.sched.find((x) => x[2] === 'planned');
  if (t.state?.startsWith('BLOCKED_BY_')) return 'blocked';
  if (t.status !== 'READY' && next) return next[1] === 'merge' ? 'wait-merge' : `queued-${next[1]}`;
  return mdlDepsMet(t, E) ? 'ready' : 'blocked';
}

// The step a plan or spec runs itself, or null while it only waits on its tasks. A planned own step
// counts once every task has landed: before that `sched` plans the landing behind the tasks' work.
function ownState(n, E = store.estate) {
  if (n.status === 'FAILED') return taskState(n, E);
  const live = runsOf(n.id, E).find((r) => r.e === null);
  if (live) return live.outcome === 'held' ? 'held' : live.step;
  const next = n.sched.find((x) => x[2] === 'planned');
  if (!next || !tasksOf(n.id, E).every((t) => taskState(t, E) === 'done')) return null;
  return next[1] === 'merge' ? 'wait-merge' : `queued-${next[1]}`;
}

const OWN_STEPS = ['review', 'fix', 'investigate'];

// One row per own step kind: a container's review rounds share a row, so a round is never a row.
function ownSteps(n, E = store.estate) {
  const runs = runsOf(n.id, E);
  return OWN_STEPS.filter((step) => n.sched.some((x) => x[1] === step)).map((step) => ({
    id: `${n.id}-${step.toUpperCase()}`,
    of: n.id,
    step,
    sched: n.sched.filter((x) => x[1] === step),
    runs: runs.filter((r) => r.step === step),
  }));
}

function stepRowState(row, E = store.estate) {
  const n = E.nodes[row.of];
  const live = row.runs.find((r) => r.e === null);
  if (live) return live.outcome === 'held' ? 'held' : row.step;
  if (row.sched.every((x) => x[2] === 'done')) return 'done';
  if (END_STATE[n.status]) return END_STATE[n.status];
  const next = n.sched.find((x) => x[2] === 'planned');
  if (next?.[1] === row.step && tasksOf(n.id, E).every((t) => taskState(t, E) === 'done')) {
    if (openDecsFor(n.id, E).some((d) => d.holds.includes(n.id))) return 'waiting';
    if (n.state?.startsWith('BLOCKED_BY_')) return 'blocked';
    return `queued-${row.step}`;
  }
  return 'pending';
}

function nodeState(n, E = store.estate) {
  if (n.kind === 'task') return taskState(n, E);
  if (END_STATE[n.status]) return END_STATE[n.status];
  const own = ownState(n, E);
  if (own) return own;
  const ts = tasksOf(n.id, E).map((t) => taskState(t, E));
  if (!ts.length) return 'ready';
  if (ts.every((s) => s === 'done')) return 'done';
  for (const s of ['failed', 'waiting', 'held', 'stuck']) if (ts.includes(s)) return s;
  if (ts.some((s) => MDL_RUNNING.includes(s) || s.startsWith('queued'))) return 'implement';
  return ts.includes('ready') ? 'ready' : 'blocked';
}

function attention(n, E = store.estate) {
  const ts = tasksOf(n.id, E);
  const ds = new Set();
  ts.forEach((t) => openDecsFor(t.id, E).forEach((d) => ds.add(d.id)));
  return {
    waiting: ds.size,
    held: ts.filter((t) => taskState(t, E) === 'held').length,
    findings: ts.reduce((a, t) => a + t.findings_open, 0),
    failed: ts.filter((t) => t.verify_failing && !isDone(t) && runsOf(t.id, E).length).length,
  };
}

// A node in a wait cycle has no wave: its planned steps read `stuck` and the map draws it one row past the last wave.
const stuckSched = (t) => t.sched.some((x) => x[2] === 'stuck');

const schedWaves = (t) => t.sched.map((x) => x[0]).filter((w) => w != null);

// The waves a node runs on, or null while none of its tasks has a wave.
function span(n, E = store.estate) {
  const now = E.meta.wave;
  const ts = tasksOf(n.id, E);
  if (!ts.length) return [now, now];
  const ws = ts.map((t) => (t.sched.length ? schedWaves(t) : [now])).filter((w) => w.length);
  if (!ws.length) return null;
  return [Math.min(...ws.map((w) => w[0])), n.merge || Math.max(...ws.map((w) => w[w.length - 1]))];
}

// The map's rows: a node in a wait cycle ends in the row past the last wave.
function mapSpan(n, E = store.estate) {
  const now = E.meta.wave;
  const band = E.meta.total + 1;
  const ts = tasksOf(n.id, E);
  if (!ts.length) return [now, now];
  const first = (t) => (t.sched.length ? schedWaves(t)[0] ?? band : now);
  const last = (t) => (stuckSched(t) ? band : t.sched.length ? schedWaves(t).at(-1) : now);
  return [Math.min(...ts.map(first)), n.merge || Math.max(...ts.map(last))];
}

const rel = (id, ctx) => (ctx && id.startsWith(`${ctx}-`) ? id.slice(ctx.length + 1) : id);

function progress(n, E = store.estate) {
  const ts = tasksOf(n.id, E);
  return [ts.filter(isDone).length, ts.length];
}

function stripCells(t, E = store.estate) {
  const rs = runsOf(t.id, E);
  const st = taskState(t, E);
  const blocked = st === 'blocked' || st === 'waiting';
  const cells = MDL_STEPS.filter((k) => t.sched.some((x) => x[1] === k)).map((k) => {
    const xs = t.sched.filter((x) => x[1] === k);
    const kr = rs.filter((r) => r.step === k);
    const last = kr[kr.length - 1];
    let s;
    if (last && last.e === null) s = last.outcome === 'held' ? 'held' : k;
    else if (xs.some((x) => x[2] === 'stuck')) s = 'stuck';
    else if (xs.some((x) => x[2] === 'planned')) s = blocked ? 'blocked' : 'pending';
    else if (k === 'review' && last?.outcome === 'reject') s = 'findings';
    else if (k === 'merge') s = last?.outcome === 'own_defect' ? 'failed' : 'done';
    else s = 'done';
    return {
      k,
      s,
      waves: xs.map((x) => x[0]).filter((w) => w != null),
      run: last || null,
      rounds: kr.length,
      findings: k === 'review' ? t.findings_open : 0,
      into: k === 'merge' ? specOf(t.id, E) : null,
      cur: !!last && last.e === null,
    };
  });
  const sp = E.nodes[specOf(t.id, E)];
  if (sp.id !== t.id) {
    const l = runsOf(sp.id, E).filter((r) => r.step === 'merge').pop();
    const s = isDone(sp) && mdlMerged(l?.outcome) ? 'done' : l && l.e === null ? 'merge' : 'pending';
    cells.push({ k: 'merge-target', s, waves: [sp.merge], run: null, rounds: 0, findings: 0, into: null, cur: false });
  }
  return cells;
}

// `filters` holds the selected values per group: `sp` specs, `pl` plans (or any ancestor of the run's
// node), `h` harnesses, `k` steps; a missing or empty group matches everything.
function mdlNodeMatch(filters, E) {
  const { sp = [], pl = [] } = filters;
  return (node) => (!sp.length || sp.includes(specOf(node, E))) && (!pl.length || [node, ...ancestors(node, E)].some((a) => pl.includes(a)));
}

function mdlRunMatch(filters, E) {
  const { h = [], k = [] } = filters;
  const onNode = mdlNodeMatch(filters, E);
  return (r) => onNode(r.node) && (!h.length || h.includes(r.harness)) && (!k.length || k.includes(r.step));
}

// A landing is not an agent run: it matches the node filters, a step filter that holds `merge`, and
// no harness filter.
function mdlLandingMatch(filters, E) {
  const { h = [], k = [] } = filters;
  const onNode = mdlNodeMatch(filters, E);
  return (l) => onNode(l.node) && (!k.length || k.includes('merge')) && !h.length;
}

// `[s, e)` pieces of the span `[s, e]` outside `cut`, in order.
function mdlMinus(s, e, cut) {
  let out = e > s ? [[s, e]] : [];
  for (const [a, b] of cut || []) out = out.flatMap(([x, y]) => (b <= x || a >= y ? [[x, y]] : [[x, Math.min(a, y)], [Math.max(b, x), y]].filter(([p, q]) => q > p)));
  return out;
}

const mdlOverlap = (s, e, cut) => (cut || []).reduce((n, [a, b]) => n + Math.max(0, Math.min(e, b) - Math.max(s, a)), 0);

const mdlMedian = (xs) => {
  if (!xs.length) return null;
  const v = [...xs].sort((p, q) => p - q);
  return v[Math.floor((v.length - 1) / 2)];
};

function mdlDescendants(id, E) {
  return E.nodes[id].children.flatMap((c) => [c, ...mdlDescendants(c, E)]);
}

const BUCKET_MAX = 200;
const MDL_BUCKET_STEP = { '30m': [0, 30], '1h': [0, 60], '6h': [0, 360], '1d': [1, 0] };

// Built on the local wall clock, never by adding milliseconds: a daylight-saving day has a 23 or 25 hour
// `1d` bucket and its `6h` buckets still start at 00, 06, 12 and 18.
function mdlBucketNext(t, width) {
  const d = new Date(t);
  const [days, mins] = MDL_BUCKET_STEP[width];
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + days, d.getHours(), d.getMinutes() + mins).getTime();
}

function buckets(from, to, width) {
  const d = new Date(from);
  const [days, mins] = MDL_BUCKET_STEP[width];
  const minute = days ? 0 : d.getHours() * 60 + d.getMinutes();
  const floored = minute - (minute % (mins || 1));
  let t = new Date(d.getFullYear(), d.getMonth(), d.getDate(), 0, floored).getTime();
  const out = [t];
  for (t = mdlBucketNext(t, width); t < to; t = mdlBucketNext(t, width)) out.push(t);
  return out;
}

function bucketOk(from, to, width) {
  return width === '1d' || buckets(from, to, width).length <= BUCKET_MAX;
}

// `fn(i, ms)` for each bucket `i` the span `[s, e]` overlaps, with the milliseconds inside it.
function mdlSplitBuckets(starts, ends, s, e, fn) {
  for (let i = 0; i < starts.length; i++) {
    const ov = Math.min(e, ends[i]) - Math.max(s, starts[i]);
    if (ov > 0) fn(i, ov);
  }
}

// `win` is `{from, to}` in milliseconds.
function figures(win, filters = {}, E = store.estate) {
  const NOW = store.now();
  const a = win.from;
  const b = win.to;
  const m = mdlRunMatch(filters, E);
  const end = Math.min(b, NOW);
  const all = E.merges.map((l) => mdlLanding(l, NOW));
  // A landing's phases are not agent time, whoever's runs they sit in. A phase hands to the next one
  // with a gap of well under a millisecond that only the timestamp's rounding turns into a piece of
  // agent time, so a phase that did not stop for an agent runs up to the next phase's start.
  const cut = {};
  all.forEach((l) =>
    (cut[l.node] = cut[l.node] || []).push(
      ...l.phases
        .map((p, i) => [p.s, p.outcome !== 'needs_agent' && i + 1 < l.phases.length ? l.phases[i + 1].s : (p.e ?? (l.state === 'running' ? NOW : p.s))])
        .filter(([s, e]) => e > s),
    ),
  );
  const runs = E.runs.map(mdlRun).filter(m);
  const rs = runs.flatMap((r) => mdlMinus(Math.max(r.s, a), Math.min(r.e ?? NOW, end), cut[r.node]).map(([s, e], i) => ({ r, s, e, first: i === 0 })));
  const agent = rs.reduce((s, x) => s + x.e - x.s, 0);
  let busy = 0;
  let cs = null;
  let ce = null;
  for (const [s, e] of rs.map((x) => [x.s, x.e]).sort((p, q) => p[0] - q[0])) {
    if (ce === null || s > ce) {
      if (ce !== null) busy += ce - cs;
      cs = s;
      ce = e;
    } else ce = Math.max(ce, e);
  }
  if (ce !== null) busy += ce - cs;
  const lands = runs
    .filter((r) => r.step === 'merge' && mdlMerged(r.outcome) && r.e >= a && r.e <= b)
    .filter((r, i, arr) => !arr.some((o, j) => j > i && o.node === r.node));
  // A merge run splits into the agent's part and the landing's; a gap between runs is a wait, and an
  // entry still measured at `stop` waits there when no run of it is live.
  const segsOf = (rr, t, segs, stop) => {
    rr.forEach((x) => {
      const xe = Math.min(x.e ?? NOW, stop);
      if (xe <= x.s) return;
      if (x.s > t) segs.push(['wait', x.s - t]);
      if (x.step === 'merge') {
        const ld = mdlOverlap(x.s, xe, cut[x.node]);
        segs.push(['merge', xe - x.s - ld]);
        if (ld) segs.push(['merge-job', ld]);
      } else segs.push([x.step, xe - x.s]);
      t = Math.max(t, xe);
    });
    if (stop > t) segs.push(['wait', stop - t]);
    return segs;
  };
  const byStart = (x, y) => x.s - y.s;
  const last = (rr) => Math.max(...rr.map((x) => x.e ?? NOW));
  const live = (rr) => rr.some((x) => x.e === null);
  const worked = runs.filter((r) => r.s <= end && (r.e ?? NOW) >= a);
  const listed = new Set();
  worked.forEach((r) => [r.node, ...ancestors(r.node, E)].forEach((id) => listed.add(id)));
  const wall = [];
  [...listed].forEach((id) => {
    const n = E.nodes[id];
    const own = runsOf(id, E).sort(byStart);
    const sub = [...own, ...mdlDescendants(id, E).flatMap((c) => runsOf(c, E))];
    const first = Math.min(...sub.map((x) => x.s));
    const merge = own.filter((x) => x.step === 'merge' && mdlMerged(x.outcome) && x.e !== null).pop();
    let stop = end;
    let how = 'running';
    if (n.status === 'FAILED') how = 'failed';
    else if (EXITED.includes(n.status)) {
      how = 'exited';
      stop = last(sub);
    } else if (merge && merge.e <= end) {
      how = 'merged';
      stop = merge.e;
    }
    const mine = own.filter((x) => x.s < stop);
    const lead = n.kind !== 'task' && (!mine.length || mine[0].s > first) ? [['tasks', (mine.length ? mine[0].s : stop) - first]] : [];
    wall.push({ id, of: null, kind: n.kind, step: null, parent: n.parent || null, v: stop - first, end: how, segs: segsOf(mine, mine.length ? mine[0].s : lead.length ? stop : first, lead, stop) });
    if (n.kind === 'task') return;
    ownSteps(n, E).forEach((row) => {
      const rr = row.runs.sort(byStart);
      if (!rr.some((x) => x.s <= end && (x.e ?? NOW) >= a && m(x))) return;
      const done = row.sched.every((x) => x[2] === 'done') && !live(rr);
      const rowEnd = live(rr) ? 'running' : done ? 'merged' : n.status === 'FAILED' ? 'failed' : EXITED.includes(n.status) ? 'exited' : 'running';
      const rowStop = rowEnd === 'merged' || rowEnd === 'exited' ? last(rr) : end;
      wall.push({ id: row.id, of: id, kind: 'step', step: row.step, parent: id, v: rowStop - rr[0].s, end: rowEnd, segs: segsOf(rr, rr[0].s, [], rowStop) });
    });
  });
  wall.sort((p, q) => q.v - p.v);
  const r1 = runs.filter((r) => r.step === 'review' && r.round === 1 && r.e >= a && r.e <= b);
  const byStep = {};
  const byHarnTier = {};
  rs.forEach((x) => {
    const d = x.e - x.s;
    const bs = (byStep[x.r.step] = byStep[x.r.step] || [0, 0]);
    bs[0] += d;
    if (x.first) bs[1]++;
    if (x.r.harness) {
      const g = (byHarnTier[x.r.harness] = byHarnTier[x.r.harness] || {});
      const c = (g[x.r.tier || 'other'] = g[x.r.tier || 'other'] || { t: 0, n: 0, models: [] });
      c.t += d;
      if (x.first) c.n++;
      if (x.r.model && !c.models.includes(x.r.model)) c.models.push(x.r.model);
    }
  });
  const sp = filters.sp || [];
  const waits = E.decisions
    .filter((d) => !sp.length || sp.includes(d.spec))
    .map((d) => ({ d, rs: Date.parse(d.raised), as: Date.parse(d.at) }))
    .filter((x) => x.d.state === 'open' || x.as >= a)
    .map((x) => ({ d: x.d, v: (x.as || NOW) - x.rs }))
    .sort((p, q) => q.v - p.v);
  const held = all.filter(mdlLandingMatch(filters, E));
  const landEnded = held.filter((l) => l.e !== null && l.e >= a && l.e <= b);
  const landParked = held.filter((l) => l.state === 'needs_agent' && l.e === null);
  const slowLand = [...landEnded, ...held.filter((l) => l.e === null && (l.state === 'running' || l.state === 'needs_agent'))].sort((p, q) => (q.active ?? -1) - (p.active ?? -1));
  const groups = {};
  held.forEach((l) => l.rows.forEach((w) => {
    if (!w.started_at) return;
    const t = Date.parse(w.started_at);
    if (t < a || t > b) return;
    const g = (groups[`${w.node}\0${w.row_key}`] = groups[`${w.node}\0${w.row_key}`] || { node: w.node, label: w.label, n: 0, max: null, fails: 0 });
    g.n++;
    if (w.seconds !== null) g.max = Math.max(g.max ?? 0, w.seconds);
    if (!w.passed) g.fails++;
  }));
  const bucketEnds = (starts, width) => starts.map((t, i) => (i + 1 < starts.length ? starts[i + 1] : mdlBucketNext(t, width)));
  const byBucketStep = (width) => {
    const starts = buckets(a, end, width);
    const ends = bucketEnds(starts, width);
    const out = starts.map((s, i) => ({ s, e: ends[i], by: {}, landing: 0 }));
    rs.forEach((x) => mdlSplitBuckets(starts, ends, x.s, x.e, (i, ms) => (out[i].by[x.r.step] = (out[i].by[x.r.step] || 0) + ms)));
    held.forEach((l) =>
      l.phases.forEach((p) => {
        const pe = p.e ?? (l.state === 'running' ? NOW : p.s);
        mdlSplitBuckets(starts, ends, Math.max(p.s, a), Math.min(pe, end), (i, ms) => (out[i].landing += ms));
      }),
    );
    return out;
  };
  const mergedPerBucket = (width) => {
    const starts = buckets(a, end, width);
    const ends = bucketEnds(starts, width);
    const out = starts.map((s, i) => ({ s, e: ends[i], n: 0 }));
    lands.forEach((r) => {
      const i = starts.findLastIndex((s) => s <= r.e);
      if (i >= 0) out[i].n++;
    });
    return out;
  };
  return {
    a,
    b,
    end,
    rs,
    agent,
    busy,
    idle: Math.max(0, end - a - busy),
    par: busy ? agent / busy : 0,
    lands,
    wall,
    fp: [r1.filter((r) => r.outcome === 'approve').length, r1.length],
    byStep,
    byHarnTier,
    waits,
    byBucketStep,
    mergedPerBucket,
    landEnded,
    landParked,
    landMed: mdlMedian(landEnded.filter((l) => l.state === 'succeeded' && l.active !== null).map((l) => l.active)),
    gateMed: mdlMedian(landEnded.filter((l) => l.gate !== null).map((l) => l.gate)),
    slowLand,
    slowRows: Object.values(groups).sort((p, q) => (q.max ?? -1) - (p.max ?? -1)),
  };
}

// The timeline's rows: every node with a run in the window, children under their parent.
function lanes(win, filters = {}, E = store.estate) {
  const now = store.now();
  const rs = E.runs.map(mdlRun).filter(mdlRunMatch(filters, E)).filter((r) => (r.e ?? now) >= win.from && r.s <= win.to);
  const has = new Set(rs.map((r) => r.node));
  const out = [];
  // A run of an abandoned or deferred task still draws its lane, so this walks every descendant, not tasksOf.
  const ran = (id) => has.has(id) || E.nodes[id].children.some(ran);
  const walk = (id, depth) => {
    const n = E.nodes[id];
    const sub = n.children.filter(ran);
    // A plan's or spec's review, fix and investigate runs draw on a lane of their own step under its children.
    const rows = n.kind === 'task' ? [] : ownSteps(n, E).map((row) => ({ row, runs: rs.filter((r) => r.node === id && r.step === row.step) })).filter((x) => x.runs.length);
    const mine = rs.filter((r) => r.node === id && !(n.kind !== 'task' && OWN_STEPS.includes(r.step)));
    if (!mine.length && !sub.length && !rows.length) return;
    out.push({ id, depth, grp: n.kind !== 'task', runs: mine });
    sub.forEach((c) => walk(c, depth + 1));
    rows.forEach(({ row, runs }) => out.push({ id: row.id, of: id, step: row.step, depth: depth + 1, grp: false, runs }));
  };
  E.meta.specs.forEach((s) => walk(s, 0));
  return { lanes: out, rs };
}

// How many items end below the viewport's bottom edge; `heights` are the items' heights in order.
function hiddenCount(heights, viewport) {
  const bottom = viewport.scrollTop + viewport.height;
  let y = 0;
  let n = 0;
  for (const h of heights) {
    y += h;
    if (y > bottom) n++;
  }
  return n;
}

// How many chips show before a `+N` chip: all of them when they fit, else as many as leave room
// for the `+N` chip of width `more`.
function cutAt(widths, room, more = 28, gap = 4) {
  const used = (n) => widths.slice(0, n).reduce((a, w) => a + w, 0) + gap * Math.max(0, n - 1);
  if (used(widths.length) <= room) return widths.length;
  let n = 0;
  while (used(n + 1) + gap + more <= room) n++;
  return n;
}
