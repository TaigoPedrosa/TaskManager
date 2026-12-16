const STATS_HARNESSES = ['claude-code', 'antigravity', 'codex', 'cursor', 'kiro', 'copilot', 'gemini'];
const STATS_STEPS = ['implement', 'review', 'fix', 'investigate', 'merge'];
const STATS_WIDTHS = ['30m', '1h', '6h', '1d'];

// The view's own state outlives a redraw: `win` is a preset key or a custom range, `f` maps a
// filter key (`sp:`, `h:`, `k:` plus a value) to true; `widths` holds the bucket width each chart asked for.
const ST = { win: { p: '7d' }, f: {}, level: 'task', open: { spec: new Set(), plan: new Set(), task: new Set() }, widths: { agent: '1d', merged: '1d' } };

const stOn = (pre) => Object.keys(ST.f).filter((k) => ST.f[k] && k.startsWith(pre)).map((k) => k.slice(pre.length));
const stFilters = () => ({ sp: stOn('sp:'), h: stOn('h:'), k: stOn('k:') });

function stGroups(E) {
  return [
    ['Spec', E.meta.specs.map((s) => [`sp:${s}`, s])],
    ['Harness', STATS_HARNESSES.map((h) => [`h:${h}`, h])],
    ['Step', STATS_STEPS.map((k) => [`k:${k}`, STEP_LABEL[k], k])],
  ].filter(([, opts]) => opts.length);
}

function stRange() {
  const w = winResolve(ST.win, store.now());
  return [w.from, w.to];
}

const stDT = (t) => pnDT(t);

// A width the window refuses gives way to the narrowest allowed width wider than it.
function stWidth(kind, F) {
  for (let i = STATS_WIDTHS.indexOf(ST.widths[kind]); i < STATS_WIDTHS.length; i++) if (bucketOk(F.a, F.end, STATS_WIDTHS[i])) return STATS_WIDTHS[i];
  return '1d';
}

function stToolbar(E) {
  const labels = {};
  stGroups(E).forEach(([g, opts]) => opts.forEach(([k, l]) => (labels[k] = [g, l])));
  const chips = Object.keys(ST.f).filter((k) => ST.f[k] && labels[k]).map((k) =>
    `<span class="chip filt"><span class="sec">${esc(labels[k][0])}</span><span>${esc(labels[k][1])}</span><button data-st="unset" data-k="${esc(k)}" aria-label="Remove filter">${I('x', 's12')}</button></span>`).join('');
  const w = winResolve(ST.win, store.now());
  const win = `<button class="btn" data-st="win" aria-haspopup="dialog" aria-expanded="false">${I(w.icon, 's14')}<span>${esc(w.label)}</span>${I('chevron-down', 's14')}</button>`;
  return `<div class="toolbar">${win}<button class="iconbtn bd${chips ? ' on' : ''}" data-st="filter" aria-label="Filter" aria-haspopup="dialog" aria-expanded="false">${I('funnel')}</button><div class="stchips">${chips}</div></div>`;
}

const stTile = (icon, label, value, graph = '', second = '') =>
  `<div class="tile"><div class="tl">${I(icon, 's14')}${label}</div><div class="tv">${value}</div>${second ? `<div class="t2">${second}</div>` : ''}<div class="tg">${graph}</div></div>`;

// Merge times are ms and read to the second, since a merge runs minutes where a step runs hours.
function stDurS(ms) {
  if (ms === null) return '';
  const x = Math.round(ms / 1000);
  if (x < 60) return `${x}s`;
  if (x < 3600) return `${Math.floor(x / 60)}m ${String(x % 60).padStart(2, '0')}s`;
  return `${Math.floor(x / 3600)}h ${String(Math.floor((x % 3600) / 60)).padStart(2, '0')}m`;
}
const stDurA = (ms) => (ms < 60000 ? stDurS(ms) : pnDur(ms));
const stSegLab = (k) => (k === 'wait' ? 'Waiting' : lkSeg(k)[0]);
const stTicks = (vs, mid, max, colour) => `<span style="position:relative;flex:1;height:100%;border-bottom:1px solid var(--rule)">${vs.map((v) => `<i style="position:absolute;left:${(v / max) * 98}%;bottom:0;width:2px;height:${v === mid ? 14 : 8}px;background:${colour}"></i>`).join('')}</span>`;
const stLandIcon = (state, cls = '') => `<span class="ic st-${lkState(state)[0]}" data-tip="${esc(lkState(state)[2])}">${I(lkState(state)[1], cls)}</span>`;
const stPhaseStack = (l, width) => `<span class="stack" style="width:${width}%">${l.phases.map((p) => {
  const e = p.e ?? (l.state === 'running' ? store.now() : p.s);
  return e > p.s ? `<i style="flex:${e - p.s} 0 0;background:${lkStep(p.k)[1]}"></i>` : '';
}).join('')}</span>`;
function stLandTip(l) {
  const now = store.now();
  const phases = l.phases.map((p) => `${lkStep(p.k)[0]} ${stDurS((p.e ?? (l.state === 'running' ? now : p.s)) - p.s)}`);
  const times = [['active', l.active], ['gate', l.gate], ['lock', l.lock], ['parked', l.parked]].filter(([, v]) => v).map(([k, v]) => `${LANDK.lab[k]} ${stDurS(v)}`);
  return [l.id, `${l.node}  ${lkState(l.state)[2]}`, ...phases, times.join('  ')].join('\n');
}

const stColour = (k) => `var(--s-${k})`;
const stStack = (by, total) => `<span class="stack" style="width:100%">${STATS_STEPS.filter((k) => by[k]).map((k) => `<i style="width:${(by[k][0] / total) * 100}%;background:${stColour(k)}"></i>`).join('')}</span>`;
const stSegbar = (f, n = 16) => `<span class="segs bar">${Array.from({ length: n }, (_, i) => `<i${i < Math.round(f * n) ? ' class="g"' : ''}></i>`).join('')}</span>`;
const stLegend = (ks) => `<span class="lg">${ks.map((k) => `<span><i style="background:${stColour(k)}"></i>${stSegLab(k)}</span>`).join('')}</span>`;
const stDayLabel = (t) => `${PN_MON[new Date(t).getMonth()]} ${new Date(t).getDate()}`;
const stOpen = (id) => `data-act="open" data-id="${esc(id)}" role="button" tabindex="0"`;

function stTiles(F, E) {
  const merged = F.mergedPerBucket(stWidth('merged', F));
  const maxLand = Math.max(1, ...merged.map((b) => b.n));
  const kept = stWallTop(F.wall, E).map((x) => x.v);
  const med = mdlMedian(kept);
  const dots = Array.from({ length: Math.min(F.fp[1], 12) }, (_, i) => `<i style="width:10px;height:10px;border-radius:2px;${i < F.fp[0] ? 'background:var(--done)' : 'border:1.5px solid var(--grey)'}"></i>`).join('');
  const ended = F.landEnded;
  const order = Object.keys(LANDK.states);
  const succeeded = ended.filter((l) => l.state === 'succeeded');
  const times = succeeded.filter((l) => l.active !== null).map((l) => l.active);
  const outcomes = [...ended].sort((x, y) => order.indexOf(x.state) - order.indexOf(y.state)).map((l) => `<i style="flex:1 1 0;max-width:8px;min-width:0;height:8px;${ended.length > 40 ? 'box-shadow:inset -1px 0 #fff' : 'border-radius:2px'};background:${lkState(l.state)[3]}" data-tip="${esc(l.node)}\n${esc(lkState(l.state)[2])}"></i>`).join('');
  const parked = F.landParked.length ? `<span class="ic st-${lkState('needs_agent')[0]}" data-tip="${lkState('needs_agent')[2]}" style="gap:4px;align-items:center">${I(lkState('needs_agent')[1], 's12')}${F.landParked.length}</span>` : '';
  return [
    stTile('plane-landing', LANDK.lab.merged, F.lands.length, merged.map((b) => `<i style="flex:1;height:${(b.n / maxLand) * 100}%;min-height:1px;background:${b.n ? 'var(--done)' : 'var(--rule)'}"></i>`).join('')),
    stTile('clock', LANDK.lab.wall, med !== null ? pnDur(med) : '—', stTicks(kept, med, Math.max(1, ...kept), 'var(--blue)')),
    stTile('timer', LANDK.lab.time, F.landMed !== null ? stDurS(F.landMed) : '—', stTicks(times, F.landMed, Math.max(1, ...times), 'var(--s-merge-job)'), F.gateMed !== null ? `${LANDK.lab.gate.toLowerCase()} ${stDurS(F.gateMed)}` : ''),
    stTile('git-merge', LANDK.lab.count, ended.length ? `${succeeded.length} of ${ended.length}` : '—', `<span style="display:flex;width:100%;gap:${ended.length > 40 ? 0 : 2}px">${outcomes}</span>`, parked),
    stTile('play', 'Agent time', pnDur(F.agent), stStack(F.byStep, F.agent || 1)),
    stTile('git-fork', 'Parallelism', F.par ? `${F.par.toFixed(1)}×` : '—', `<span class="stack" style="width:100%;background:var(--rule);border-radius:4px"><i style="width:${Math.min(1, F.par / 4) * 100}%;background:var(--sec)"></i></span>`),
    stTile('circle-check', 'First-pass review', F.fp[1] ? `${F.fp[0]} of ${F.fp[1]}` : '—', dots),
  ].join('');
}

const stGap = (n) => (n <= 31 ? 2 : n <= 96 ? 1 : 0);

function stAxis(bs, max) {
  const step = Math.ceil(bs.length / max);
  return `<div class="vx">${bs.map((b, i) => (i % step ? '' : `<span style="left:${((i + 0.5) / bs.length) * 100}%">${new Date(b.s).getHours() === 0 && new Date(b.s).getMinutes() === 0 ? stDayLabel(b.s) : pnT(b.s)}</span>`)).join('')}</div>`;
}

const stBucketTip = (b, body) => `${stDayLabel(b.s)} ${pnT(b.s)} – ${stDayLabel(b.e)} ${pnT(b.e)}\n${body}`;

function stWidthControl(kind, label, F) {
  const w = stWidth(kind, F);
  return `<span class="seg xs" role="radiogroup" aria-label="${label}">${STATS_WIDTHS.map((x) => {
    const off = !bucketOk(F.a, F.end, x);
    return `<button class="${x === w ? 'on' : ''}${off ? ' dis' : ''}" role="radio" aria-checked="${x === w}" tabindex="${x === w ? 0 : -1}"${off ? ' aria-disabled="true"' : ''} data-st="width" data-chart="${kind}" data-w="${x}">${x}</button>`;
  }).join('')}</span>`;
}

function stAgentCard(F, steps) {
  const bs = F.byBucketStep(stWidth('agent', F));
  const max = Math.max(1, ...bs.map((b) => Math.max(Object.values(b.by).reduce((x, y) => x + y, 0), b.landing)));
  const cols = bs.map((b) => `<div class="c" tabindex="0" data-tip="${esc(stBucketTip(b, `${steps.map((k) => `${STEP_LABEL[k]} ${pnDur(b.by[k] || 0)}`).join('\n')}\n${stSegLab('merge-job')} ${stDurA(b.landing)}`))}"><span class="k">${steps.filter((k) => b.by[k]).map((k) => `<i style="height:${(b.by[k] / max) * 150}px;background:${stColour(k)}"></i>`).join('')}</span>${b.landing ? `<i class="ld" style="height:${Math.max(2, (b.landing / max) * 150)}px"></i>` : '<i class="ld"></i>'}</div>`).join('');
  const maxS = Math.max(1, ...steps.map((k) => F.byStep[k][0]));
  const agg = steps.map((k) => `<div class="hb" tabindex="0" data-tip="${STEP_LABEL[k]}\n${pnDur(F.byStep[k][0])} over ${F.byStep[k][1]} steps"><span class="hlab">${SI(k, 's14', '')}${STEP_LABEL[k]}</span><span class="stack"><i style="width:${(F.byStep[k][0] / maxS) * 100}%;background:${stColour(k)}"></i></span><span class="v">${pnDur(F.byStep[k][0])}</span><span class="c">${F.byStep[k][1]}</span></div>`).join('');
  return `<div class="chart" id="agent"><h3>Agent time${stLegend([...steps, 'merge-job'])}${stWidthControl('agent', 'Agent time width', F)}</h3><div class="vb pair" style="gap:${stGap(bs.length)}px">${cols}</div>${stAxis(bs, 14)}<div class="sep" role="separator"></div><h3 class="h3b">Aggregate</h3>${agg}</div>`;
}

function stMergedCard(F) {
  const bs = F.mergedPerBucket(stWidth('merged', F));
  const max = Math.max(1, ...bs.map((b) => b.n));
  const count = bs.length <= 14;
  const cols = bs.map((b) => `<div class="c" tabindex="0" data-tip="${esc(stBucketTip(b, `${b.n} merged`))}">${b.n ? `<i style="height:${(b.n / max) * 120}px;background:var(--done)"></i>${count ? `<b>${b.n}</b>` : ''}` : ''}</div>`).join('');
  return `<div class="chart" id="merged"><h3>${LANDK.lab.merged}${stWidthControl('merged', 'Merged width', F)}</h3><div class="vb" style="gap:${stGap(bs.length)}px;height:150px">${cols}</div>${stAxis(bs, 7)}</div>`;
}

const stPlanless = (id, E) => E.nodes[id].children.every((c) => E.nodes[c].kind !== 'plan');

// The entries a level lists at its top: the rest sit under them, behind a chevron.
function stWallTop(wall, E) {
  const pick = {
    spec: (e) => e.kind === 'spec',
    plan: (e) => e.kind === 'plan' || (e.kind === 'spec' && stPlanless(e.id, E)),
    task: (e) => e.kind === 'task' || e.kind === 'step',
  }[ST.level];
  return wall.filter(pick);
}

function stWallRows(wall, E) {
  const kids = (id) => wall.filter((e) => e.parent === id || e.of === id).sort((x, y) => y.v - x.v);
  const rows = [];
  const walk = (e, depth) => {
    const sub = ST.level !== 'task' && e.kind !== 'task' && e.kind !== 'step' ? kids(e.id) : [];
    rows.push({ e, depth, expand: sub.length > 0 });
    if (sub.length && ST.open[ST.level].has(e.id)) sub.forEach((c) => walk(c, depth + 1));
  };
  [...stWallTop(wall, E)].sort((x, y) => y.v - x.v).forEach((e) => walk(e, 0));
  return rows;
}

const ST_WALL_END = { failed: 'failed', running: 'running', exited: 'abandoned' };

function stWallIcon(e) {
  const state = ST_WALL_END[e.end];
  if (state) return SI(state, 's14');
  if (e.kind === 'step') return `<span class="ic st-${e.step}" data-tip="${STEP_LABEL[e.step]}">${I(STATE_ICON[e.step], 's14')}</span>`;
  return `<span class="ic sec" data-tip="${LANDK.kinds[e.kind][1]}">${I(LANDK.kinds[e.kind][0], 's14')}</span>`;
}

function stLevelControl() {
  return `<span class="seg xs" role="radiogroup" aria-label="${LANDK.lab.wall} level">${['spec', 'plan', 'task'].map((k) => `<button class="${ST.level === k ? 'on' : ''}" role="radio" aria-checked="${ST.level === k}" tabindex="${ST.level === k ? 0 : -1}" data-st="level" data-k="${k}">${k[0].toUpperCase() + k.slice(1)}</button>`).join('')}</span>`;
}

function stWallChart(F, steps, E) {
  const rows = stWallRows(F.wall, E);
  const maxL = Math.max(1, ...rows.map((r) => r.e.v));
  const keys = [...steps, ...['tasks', 'merge-job', 'wait'].filter((k) => rows.some((r) => r.e.segs.some((g) => g[0] === k)))];
  const body = rows.map(({ e, depth, expand }) => {
    const open = ST.open[ST.level].has(e.id);
    const chev = expand ? `<button class="iconbtn chv" data-st="toggle" data-id="${esc(e.id)}" aria-expanded="${open}" aria-label="${esc(e.id)}">${I(open ? 'chevron-down' : 'chevron-right', 's14')}</button>` : '<span></span>';
    const tip = `${e.id}\n${e.segs.map(([k, v]) => `${stSegLab(k)} ${stDurA(v)}`).join('\n')}`;
    return `<div class="hb wall" tabindex="0" style="grid-template-columns:24px 16px minmax(0,230px) minmax(0,1fr) 64px;padding-left:${depth * 20}px" data-tip="${esc(tip)}">${chev}${stWallIcon(e)}<span class="mono trunc" data-act="open" data-id="${esc(e.of || e.id)}" role="button" tabindex="0">${esc(e.id)}</span><span class="stack" style="width:${(e.v / maxL) * 100}%">${e.segs.map(([k, v]) => `<i style="flex:${v} 0 0;background:${stColour(k)}"></i>`).join('')}</span><span class="v">${pnDur(e.v)}</span></div>`;
  }).join('');
  return `<div class="chart" id="wall"><h3>${LANDK.lab.wall}${stLegend(keys)}${stLevelControl()}</h3><div class="cbody">${body || '<span class="sec">—</span>'}</div></div>`;
}

function stSlowLandings(F) {
  const maxSl = Math.max(1, ...F.slowLand.map((l) => l.active || 0));
  const used = [...new Set(F.slowLand.flatMap((l) => l.phases.map((p) => p.k)))];
  const legend = used.length ? `<span class="lg">${used.map((k) => `<span><i style="background:${lkStep(k)[1]}"></i>${lkStep(k)[0]}</span>`).join('')}</span>` : '';
  const rows = F.slowLand.map((l) => `<div class="hb" style="grid-template-columns:16px minmax(0,220px) minmax(0,1fr) 72px" ${stOpen(l.node)} data-tip="${esc(stLandTip(l))}">${stLandIcon(l.state, 's14')}<span class="mono trunc">${esc(l.node)}</span>${stPhaseStack(l, ((l.active || 0) / maxSl) * 100)}<span class="v">${stDurS(l.active)}</span></div>`).join('');
  return `<div class="chart"><h3>${LANDK.lab.slow}${legend}</h3><div class="cbody">${rows || '<span class="sec">—</span>'}</div></div>`;
}

function stSlowRows(F) {
  const rows = F.slowRows.map((g) => `<tr class="click" ${stOpen(g.node)}><td data-tip="${esc(g.label)}">${esc(g.label)}</td><td data-tip="${esc(g.node)}">${esc(g.node)}</td><td class="r">${g.max === null ? '' : stDurS(g.max * 1000)}</td><td class="r">${g.n}</td><td class="r">${g.fails ? `<span class="ic st-failed" style="gap:3px;align-items:center">${I('octagon-x', 's12')}${g.fails}</span>` : '<span class="sec">0</span>'}</td></tr>`).join('');
  const table = `<table class="tbl"><colgroup><col><col style="width:30%"><col style="width:76px"><col style="width:56px"><col style="width:56px"></colgroup><tr><th class="sticky">Check</th><th class="sticky">Node</th><th class="sticky r">Max</th><th class="sticky r">Runs</th><th class="sticky r">Fails</th></tr>${rows}</table>`;
  return `<div class="chart"><h3>${LANDK.lab.rows}</h3><div class="cbody">${F.slowRows.length ? table : '<span class="sec">—</span>'}</div></div>`;
}

function stSpecTable(E, F) {
  const on = stOn('sp:');
  const rows = E.meta.specs.filter((s) => !on.length || on.includes(s)).map((s) => {
    const n = E.nodes[s];
    const [d, t] = progress(n, E);
    const at = F.rs.filter((x) => specOf(x.r.node, E) === s).reduce((a, x) => a + x.e - x.s, 0);
    const wall = F.wall.find((x) => x.id === s);
    const sp = span(n, E);
    return `<tr class="click" ${stOpen(s)}><td><span class="spname">${SI(nodeState(n, E), 's14')}<span class="trunc">${esc(s)}</span></span></td><td>${stSegbar(t ? d / t : 0)}</td><td>${d} / ${t}</td><td>${at ? pnDur(at) : '—'}</td><td>${wall ? pnDur(wall.v) : '—'}</td><td>${sp ? (sp[0] === sp[1] ? sp[0] : `${sp[0]}–${sp[1]}`) : '—'}</td></tr>`;
  }).join('');
  return `<div class="chart"><h3>By spec</h3><table class="tbl"><colgroup><col style="width:30%"><col style="width:100px"><col><col><col><col></colgroup><tr><th></th><th></th><th>${LANDK.lab.merged}</th><th>Agent time</th><th>${LANDK.lab.wall}</th><th>Waves</th></tr>${rows}</table></div>`;
}

const TIER_ORDER = ['light', 'standard', 'strong'];
const stGroupTime = (g) => Object.values(g).reduce((a, x) => a + x.t, 0);

function stHarnessTier(F) {
  const groups = Object.entries(F.byHarnTier).sort(([, p], [, q]) => stGroupTime(q) - stGroupTime(p));
  const max = Math.max(1, ...groups.flatMap(([, g]) => Object.values(g).map((x) => x.t)));
  const body = groups
    .map(([h, g]) => {
      const bars = [...TIER_ORDER, 'other']
        .filter((t) => g[t])
        .map((t) => {
          const x = g[t];
          const lead = t === 'other' ? '<span class="tl-other">Other</span>' : `<span class="ic tier-${t}" role="img" aria-label="${t}">${I(TIER_ICON[t], 's14')}</span>`;
          const tip = `${h}\n${t === 'other' ? 'Other' : t}\n${x.models.join(', ') || '—'}\n${x.n} steps  ${pnDur(x.t)}`;
          const fill = t === 'other' ? 'var(--grey)' : `var(--t-${t})`;
          return `<div class="hb tier" tabindex="0" data-tip="${esc(tip)}">${lead}<span class="stack"><i style="width:${(x.t / max) * 100}%;background:${fill}"></i></span><span class="v">${pnDur(x.t)}</span></div>`;
        })
        .join('');
      return `<div class="hgroup"><span class="run h-${esc(h)}">${esc(h)}</span><div>${bars}</div></div>`;
    })
    .join('');
  return `<div class="chart" id="harness"><h3>By harness and tier</h3>${body || '<span class="sec">—</span>'}</div>`;
}

function stSideCharts(F) {
  const maxW = Math.max(1, ...F.waits.map((w) => w.v));
  const decIcon = (d) => (d.state === 'open' ? 'waiting' : d.state === 'withdrawn' ? 'withdrawn' : 'done');
  return `${stMergedCard(F)}
   <div class="chart"><h3>Longest waits</h3><div class="cbody">${F.waits.map((w) => `<div class="hb" style="grid-template-columns:16px minmax(0,1fr) minmax(0,1fr) 64px" ${stOpen(w.d.id)} data-tip="${esc(w.d.question)}">${SI(decIcon(w.d), 's14', '')}<span class="mono trunc">${esc(w.d.slug)}</span><span class="stack"><i style="width:${(w.v / maxW) * 100}%;background:${w.d.state === 'open' ? 'var(--needs)' : 'var(--grey)'}"></i></span><span class="v">${pnDur(w.v)}</span></div>`).join('') || '<span class="sec">—</span>'}</div></div>`;
}

function renderStats(root) {
  const E = store.estate;
  const [from, to] = stRange();
  const F = figures({ from, to }, stFilters(), E);
  const bar = stToolbar(E);
  root.innerHTML = `<div class="page statspage" data-stats>${bar}${F.rs.length || F.lands.length || F.slowLand.length ? stBody(E, F) : `<div class="stempty">${I('calendar', 's20')}<span>No steps from ${stDT(F.a)} to ${stDT(F.end)}</span></div>`}</div>`;
  const row = root.querySelector('.stchips');
  fitChips(row);
  root.querySelector('.page').addEventListener('click', stAct);
  root.querySelector('.page').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || (e.key === ' ' && e.target.matches('[role="button"]'))) stAct(e);
    else if (e.target.matches('[data-st="width"]')) stArrow(e);
  });
}

function stBody(E, F) {
  const steps = STATS_STEPS.filter((k) => F.byStep[k]);
  return `<div class="tiles">${stTiles(F, E)}</div><div class="cols2"><div>${stAgentCard(F, steps)}${stWallChart(F, steps, E)}${stSlowLandings(F)}${stSlowRows(F)}${stSpecTable(E, F)}${stHarnessTier(F)}</div><div>${stSideCharts(F)}</div></div>`;
}

// A redraw replaces the trigger a popover is anchored to.
function stRetarget(sel) {
  const trigger = document.querySelector(`#main ${sel}`);
  trigger.setAttribute('aria-expanded', 'true');
  POP.trigger = trigger;
}

// A radio group's arrows move the choice to the next width the window allows, wrapping at the ends.
function stArrow(e) {
  const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
  if (!step) return;
  e.preventDefault();
  const all = [...e.target.parentNode.querySelectorAll('[data-st="width"]')];
  const open = all.filter((b) => b.getAttribute('aria-disabled') !== 'true');
  const next = open[(open.indexOf(e.target) + step + open.length) % open.length] || (step > 0 ? open[0] : open[open.length - 1]);
  if (next && next !== e.target) stAct({ type: 'click', target: next });
}

function stAct(e) {
  const el = e.target.closest('[data-st], [data-act="open"]');
  if (!el) return;
  if (e.type === 'keydown') e.preventDefault();
  if (el.getAttribute('data-act') === 'open') return go({ item: el.getAttribute('data-id') });
  const what = el.getAttribute('data-st');
  if (what === 'width') {
    if (el.getAttribute('aria-disabled') === 'true') return;
    ST.widths[el.getAttribute('data-chart')] = el.getAttribute('data-w');
    draw();
    document.querySelector(`#main [data-st="width"][data-chart="${el.getAttribute('data-chart')}"][aria-checked="true"]`).focus();
  } else if (what === 'level') {
    ST.level = el.getAttribute('data-k');
    draw();
    document.querySelector('#main [data-st="level"][aria-checked="true"]').focus();
  } else if (what === 'toggle') {
    const id = el.getAttribute('data-id');
    const open = ST.open[ST.level];
    if (!open.delete(id)) open.add(id);
    const at = document.querySelector('#main #wall .cbody').scrollTop;
    draw();
    document.querySelector('#main #wall .cbody').scrollTop = at;
    document.querySelector(`#main [data-st="toggle"][data-id="${id}"]`).focus();
  } else if (what === 'unset') {
    delete ST.f[el.getAttribute('data-k')];
    draw();
  } else if (what === 'filter') {
    openFilter(el, {
      groups: stGroups(store.estate),
      on: ST.f,
      onToggle: (key, checked) => {
        ST.f[key] = checked;
        draw();
        stRetarget('[data-st="filter"]');
      },
      onClear: () => {
        ST.f = {};
        draw();
      },
    });
  } else if (what === 'win') {
    const w = winResolve(ST.win, store.now());
    openWindowPicker(el, {
      current: ST.win.p,
      text: ST.win.p === 'custom' ? ST.win.text : w.label,
      now: store.now(),
      onPreset: (p) => {
        ST.win = { p };
        draw();
        stRetarget('[data-st="win"]');
      },
      onApply: (win) => {
        ST.win = { p: 'custom', ...win };
        draw();
        stRetarget('[data-st="win"]');
      },
    });
  }
}

// Chips cut by `+N` live in a popover outside the page, so their remove buttons answer here.
document.addEventListener('click', (e) => {
  const b = e.target.closest?.('.chiplist [data-st="unset"]');
  if (b && route.view === 'stats') {
    delete ST.f[b.getAttribute('data-k')];
    draw();
  }
});

const STATS_CSS = `
.statspage .stchips{flex:1;min-width:0;display:flex;gap:6px;align-items:center;overflow:hidden}
.stempty{padding:48px 0;text-align:center;color:var(--sec);display:flex;flex-direction:column;align-items:center;gap:12px}
.tiles{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:12px}
.statspage .tile{height:124px;background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:14px 16px;display:flex;flex-direction:column;gap:6px;min-width:0}
.tile .tl{color:var(--sec);font-weight:500;display:flex;align-items:center;gap:6px;font-size:12px;white-space:nowrap;flex-wrap:wrap}
.tile .tl .seg.xs{margin-left:0}.tile .tl .seg.xs button{padding:0 4px;font-size:10px}
.tile .tv{font:500 22px/1.1 JBM,monospace;letter-spacing:-.02em;white-space:nowrap}
.tile .t2{font:12px JBM,monospace;color:var(--sec);display:flex;align-items:center;gap:4px;height:16px}
.tile .tg{margin-top:auto;height:14px;display:flex;align-items:flex-end;gap:2px;min-width:0}
.chart{background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:16px;min-width:0;display:flex;flex-direction:column}
.chart h3{margin:0 0 14px;font-size:13px;font-weight:500;display:flex;align-items:center;gap:12px;min-height:26px}
.chart h3.h3b{margin:14px 0 8px}
.chart .sep{height:1px;background:var(--border);margin:18px 0 0}
.lg{margin-left:auto;display:flex;gap:12px;font-weight:400;color:var(--sec);font-size:12px;flex-wrap:wrap;justify-content:flex-end}
.lg span{display:inline-flex;align-items:center;gap:5px}.lg i{width:10px;height:10px;border-radius:2px;display:inline-block}
.cbody{max-height:480px;overflow-y:auto}
.cols2{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:16px;margin-top:16px;align-items:start}
.cols2>div:first-child{grid-column:span 8}.cols2>div:last-child{grid-column:span 4}
.cols2>div{display:flex;flex-direction:column;gap:16px;min-width:0}
.hb{display:grid;grid-template-columns:minmax(0,150px) minmax(0,1fr) 64px 40px;gap:10px;align-items:center;height:26px}
.hb .v{text-align:right;font:500 12px JBM,monospace}.hb .c{text-align:right;font:12px JBM,monospace;color:var(--sec)}
.hb[data-act]{cursor:pointer}.hb[data-act]:hover,.hb.wall:hover{background:var(--alt)}
.hb.wall{gap:6px}.hb.wall .chv{width:24px;height:24px}.hb.wall [data-act]{cursor:pointer}
.hlab{display:flex;gap:6px;align-items:center}
.hgroup{display:grid;grid-template-columns:130px minmax(0,1fr);gap:10px;align-items:start;padding:8px 0;border-top:1px solid var(--rule)}
.hgroup:first-of-type{border-top:0;padding-top:0}
.hgroup .run{margin-top:3px;justify-self:start}
.hb.tier{grid-template-columns:48px minmax(0,1fr) 64px}
.hb.tier .ic{justify-content:center}
.ic.tier-light{color:var(--t-light)}.ic.tier-standard{color:var(--t-standard)}.ic.tier-strong{color:var(--t-strong)}
.tl-other{font-size:12px;color:var(--sec);text-align:center}
.hb.tier .stack i{border-radius:0 4px 4px 0}
@media (max-width:700px){.hgroup{grid-template-columns:1fr}}
.stack{display:flex;height:12px;gap:2px;min-width:0}
.stack i{height:100%;display:block;min-width:2px}
.stack i:last-child{border-radius:0 4px 4px 0}
.vb{display:flex;align-items:flex-end;height:170px;border-bottom:1px solid var(--border)}
.vb .c{flex:1;min-width:0;display:flex;flex-direction:column-reverse;align-items:center;gap:2px;height:100%}
.vb .c i{width:min(32px,70%);display:block}
.vb .c i:last-of-type{border-radius:4px 4px 0 0}
.vb .c b{font:500 11px JBM,monospace;margin-bottom:2px}
.vb .c:hover{background:var(--alt)}
.vx{position:relative;height:20px;margin-top:6px}
.vx span{position:absolute;top:0;transform:translateX(-50%);white-space:nowrap;font:11px JBM,monospace;color:var(--sec)}
.tbl{width:100%;border-collapse:collapse;table-layout:fixed}
.tbl th{font-weight:400;color:var(--sec);font-size:12px;text-align:left;padding:0 8px 8px}
.tbl td{padding:8px;border-top:1px solid var(--rule);font:12px JBM,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tbl td:first-child,.tbl th:first-child{padding-left:0}
.tbl tr.click{cursor:pointer}.tbl tr.click:hover td{background:var(--alt)}
.spname{display:flex;gap:8px;align-items:center;min-width:0}
.hbar{display:flex;gap:8px;align-items:center}.hbar .stack{flex:1}
.seg.xs{margin-left:auto;padding:1px}.seg.xs button{height:20px;padding:0 6px;font-size:11px}
.vb.pair .c{flex-direction:row;align-items:flex-end;justify-content:center;gap:0}
.vb.pair .c>.k{display:flex;flex-direction:column-reverse;gap:0;flex:7 1 0;min-width:1px}
.vb.pair .c>.k i{width:100%;min-height:1px}.vb.pair .c>.k i:last-of-type{border-radius:2px 2px 0 0}
.vb.pair .c>i.ld{width:auto;flex:3 1 0;min-width:1px;border-radius:2px 2px 0 0;background:var(--s-merge-job)}
.seg button.dis{color:var(--grey);cursor:not-allowed}
.seg button:not(.on):not(.dis):hover{background:var(--alt);color:var(--text)}
.tbl th.sticky{position:sticky;top:0;background:#fff;z-index:1}
.tbl td.r,.tbl th.r{text-align:right}
.segs.bar i{width:4px;height:10px}.segs i.g{background:var(--done)}
@media (max-width:1100px){.tiles{grid-template-columns:repeat(4,minmax(0,1fr))}.cols2>div:first-child,.cols2>div:last-child{grid-column:span 12}}
@media (max-width:700px){.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}.page.statspage{padding:16px}}
`;
if (document.head) {
  const style = document.createElement('style');
  style.id = 'stats-css';
  style.textContent = STATS_CSS;
  document.head.appendChild(style);
}

// A preset window ends at the clock, so it moves on between snapshots.
if (!window.STATIC_DATA) setInterval(() => { if (route.view === 'stats' && (ST.win.p !== 'custom' || ST.win.live)) draw(); }, 60000);
