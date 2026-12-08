// Pure derivations over the estate document. Every function takes the document last and reads
// `store.estate` only when it is left out, so a test needs no store.
const MDL_STEPS = ['implement', 'review', 'fix', 'merge'];
const MDL_RUNNING = ['implement', 'review', 'fix', 'merge', 'investigate', 'wait-merge'];

// The store patches the document in place, so nothing here caches on it. `E.runs` arrives ordered
// by start, and a node's runs never overlap: a new claim closes the one before it.
const mdlRun = (r) => ({ ...r, s: Date.parse(r.start), e: r.end ? Date.parse(r.end) : null });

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

const isDone = (t) => t.status === 'COMPLETED' || t.status === 'LANDED';

// A landing hold holds only its own node, and only once that node's next step is its landing: a
// merge to claim, or a parked landing job, which the server shows as awaiting a decision.
function landingNext(n) {
  if (!n) return false;
  if (n.status === 'MERGING') return n.state === 'AWAITING_DECISION';
  return n.sched.find((x) => x[2] === 'planned')?.[1] === 'merge';
}

function openDecsFor(id, E = store.estate) {
  const up = ancestors(id, E);
  const holds = (d, h) => (d.landing || []).includes(h) ? h === id && landingNext(E.nodes[id]) : h === id || up.includes(h);
  return E.decisions.filter((d) => d.state === 'open' && d.holds.some((h) => holds(d, h)));
}

const mdlDepsMet = (t, E) => t.deps.every((d) => tasksOf(d, E).every(isDone));

function taskState(t, E = store.estate) {
  if (isDone(t)) return 'landed';
  if (t.status === 'FAILED') {
    const step = t.sched.find((x) => x[1] === 'investigate' && x[2] !== 'done');
    if (!step) return 'failed';
    return step[2] === 'running' ? 'investigate' : 'queued-investigate';
  }
  if (openDecsFor(t.id, E).length) return 'waiting';
  const live = runsOf(t.id, E).find((r) => r.e === null);
  if (live) return live.outcome === 'held' ? 'held' : live.step;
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
  if (!next || !tasksOf(n.id, E).every((t) => taskState(t, E) === 'landed')) return null;
  return next[1] === 'merge' ? 'wait-merge' : `queued-${next[1]}`;
}

function nodeState(n, E = store.estate) {
  if (n.kind === 'task') return taskState(n, E);
  const own = ownState(n, E);
  if (own) return own;
  const ts = tasksOf(n.id, E).map((t) => taskState(t, E));
  if (!ts.length) return n.archived || n.status === 'COMPLETED' || n.status === 'LANDED' ? 'landed' : 'ready';
  if (ts.every((s) => s === 'landed')) return 'landed';
  for (const s of ['failed', 'waiting', 'held']) if (ts.includes(s)) return s;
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

function span(n, E = store.estate) {
  const now = E.meta.wave;
  const first = (t) => (t.sched.length ? t.sched[0][0] : now);
  const last = (t) => (t.sched.length ? t.sched[t.sched.length - 1][0] : now);
  const ts = tasksOf(n.id, E);
  return ts.length ? [Math.min(...ts.map(first)), n.land || Math.max(...ts.map(last))] : [now, now];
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
    else if (xs.some((x) => x[2] === 'planned')) s = blocked ? 'blocked' : 'pending';
    else if (k === 'review' && last?.outcome === 'reject') s = 'findings';
    else if (k === 'merge') s = last?.outcome === 'landed' ? 'landed' : last?.outcome === 'own_defect' ? 'failed' : 'done';
    else s = 'done';
    return {
      k,
      s,
      waves: xs.map((x) => x[0]),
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
    const s = sp.status === 'LANDED' || (isDone(sp) && l?.outcome === 'landed') ? 'landed' : l && l.e === null ? 'merge' : 'pending';
    cells.push({ k: 'land', s, waves: [sp.land], run: null, rounds: 0, findings: 0, into: null, cur: false });
  }
  return cells;
}

// `filters` holds the selected values per group: `sp` specs, `pl` plans (or any ancestor of the run's
// node), `h` harnesses, `k` steps; a missing or empty group matches everything.
function mdlRunMatch(filters, E) {
  const { sp = [], pl = [], h = [], k = [] } = filters;
  return (r) => (!sp.length || sp.includes(specOf(r.node, E))) && (!pl.length || [r.node, ...ancestors(r.node, E)].some((a) => pl.includes(a))) && (!h.length || h.includes(r.harness)) && (!k.length || k.includes(r.step));
}

// `win` is `{from, to}` in milliseconds.
function figures(win, filters = {}, E = store.estate) {
  const NOW = store.now();
  const a = win.from;
  const b = win.to;
  const m = mdlRunMatch(filters, E);
  const end = Math.min(b, NOW);
  const runs = E.runs.map(mdlRun).filter(m);
  const rs = runs.map((r) => ({ r, s: Math.max(r.s, a), e: Math.min(r.e ?? NOW, end) })).filter((x) => x.e > x.s);
  const agent = rs.reduce((s, x) => s + x.e - x.s, 0);
  let busy = 0;
  let cs = 0;
  let ce = 0;
  for (const [s, e] of rs.map((x) => [x.s, x.e]).sort((p, q) => p[0] - q[0])) {
    if (s > ce) {
      busy += ce - cs;
      cs = s;
      ce = e;
    } else ce = Math.max(ce, e);
  }
  busy += ce - cs;
  const lands = runs
    .filter((r) => r.step === 'merge' && r.outcome === 'landed' && r.e >= a && r.e <= b && E.nodes[r.node].kind === 'task')
    .filter((r, i, arr) => !arr.some((o, j) => j > i && o.node === r.node));
  const lead = lands
    .map((r) => {
      const rr = runsOf(r.node, E).filter((x) => x.s <= r.e);
      const segs = [];
      let t = rr[0].s;
      rr.forEach((x) => {
        if (x.s > t) segs.push(['wait', x.s - t]);
        segs.push([x.step, x.e - x.s]);
        t = x.e;
      });
      return { id: r.node, v: r.e - rr[0].s, segs };
    })
    .sort((p, q) => q.v - p.v);
  const med = lead.map((x) => x.v).sort((p, q) => p - q)[Math.floor((lead.length - 1) / 2)] || 0;
  const r1 = runs.filter((r) => r.step === 'review' && r.round === 1 && r.e >= a && r.e <= b);
  const byStep = {};
  const byHarn = {};
  const byTier = {};
  const byDayStep = {};
  const landDay = {};
  rs.forEach((x) => {
    const d = x.e - x.s;
    const bs = (byStep[x.r.step] = byStep[x.r.step] || [0, 0]);
    bs[0] += d;
    bs[1]++;
    if (x.r.harness) {
      const h = (byHarn[x.r.harness] = byHarn[x.r.harness] || { t: 0, n: 0, models: new Set(), tiers: new Set() });
      h.t += d;
      h.n++;
      if (x.r.model) h.models.add(x.r.model);
      if (x.r.tier) h.tiers.add(x.r.tier);
    }
    if (x.r.tier) {
      const bt = (byTier[x.r.tier] = byTier[x.r.tier] || [0, 0]);
      bt[0] += d;
      bt[1]++;
    }
    const k = mdlDay(x.s);
    byDayStep[k] = byDayStep[k] || {};
    byDayStep[k][x.r.step] = (byDayStep[k][x.r.step] || 0) + d;
  });
  lands.forEach((r) => {
    const k = mdlDay(r.e);
    landDay[k] = (landDay[k] || 0) + 1;
  });
  const days = [];
  for (let t = new Date(a).setHours(0, 0, 0, 0); t <= end; t += 86400000) days.push(mdlDay(t));
  const sp = filters.sp || [];
  const waits = E.decisions
    .filter((d) => !sp.length || sp.includes(d.spec))
    .map((d) => ({ d, rs: Date.parse(d.raised), as: Date.parse(d.at) }))
    .filter((x) => x.d.state === 'open' || x.as >= a)
    .map((x) => ({ d: x.d, v: (x.as || NOW) - x.rs }))
    .sort((p, q) => q.v - p.v);
  const open = E.decisions.filter((d) => d.state === 'open');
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
    lead,
    med,
    fp: [r1.filter((r) => r.outcome === 'approve').length, r1.length],
    byStep,
    byHarn,
    byTier,
    byDayStep,
    landDay,
    days,
    waits,
    open: open.length,
    longest: open.length ? Math.max(...open.map((d) => NOW - Date.parse(d.raised))) : 0,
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
    if (!has.has(id) && !sub.length) return;
    out.push({ id, depth, grp: n.kind !== 'task', runs: rs.filter((r) => r.node === id) });
    sub.forEach((c) => walk(c, depth + 1));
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

const PANEL_GAP = 16;
const PANEL_LEFT_MIN = 32;

// Pixels Now's board scrolls left so the column `col` ends PANEL_GAP left of the panel, never
// pushing the column's left edge under PANEL_LEFT_MIN.
function panelShift(col, panelLeft) {
  const want = col.right - (panelLeft - PANEL_GAP);
  return Math.max(0, Math.min(want, col.left - PANEL_LEFT_MIN));
}
