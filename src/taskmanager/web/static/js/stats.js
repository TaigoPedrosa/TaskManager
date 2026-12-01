const STATS_HARNESSES = ['claude-code', 'antigravity', 'codex', 'cursor', 'kiro', 'copilot', 'gemini'];
const STATS_STEPS = ['implement', 'review', 'fix', 'merge'];

// The view's own state outlives a redraw: `win` is a preset key or a custom range, `f` maps a
// filter key (`sp:`, `h:`, `k:` plus a value) to true.
const ST = { win: { p: '7d' }, f: {} };

const stOn = (pre) => Object.keys(ST.f).filter((k) => ST.f[k] && k.startsWith(pre)).map((k) => k.slice(pre.length));
const stFilters = () => ({ sp: stOn('sp:'), h: stOn('h:'), k: stOn('k:') });

function stGroups(E) {
  return [
    ['Spec', E.meta.specs.map((s) => [`sp:${s}`, s])],
    ['Harness', STATS_HARNESSES.map((h) => [`h:${h}`, h])],
    ['Step', STATS_STEPS.map((k) => [`k:${k}`, STEP_LABEL[k], k])],
  ].filter(([, opts]) => opts.length);
}

function stRange(E) {
  if (ST.win.p === 'custom') return [ST.win.from, ST.win.to];
  const now = store.now();
  return [now - PRESETS.find((x) => x[0] === ST.win.p)[2] * 60000, now];
}

const stDT = (t) => pnDT(t);

function stWinLabel() {
  return ST.win.p === 'custom' ? `${stDT(ST.win.from)} – ${stDT(ST.win.to)}` : PRESETS.find((x) => x[0] === ST.win.p)[1];
}

function stToolbar(E) {
  const labels = {};
  stGroups(E).forEach(([g, opts]) => opts.forEach(([k, l]) => (labels[k] = [g, l])));
  const chips = Object.keys(ST.f).filter((k) => ST.f[k] && labels[k]).map((k) =>
    `<span class="chip filt"><span class="sec">${esc(labels[k][0])}</span><span>${esc(labels[k][1])}</span><button data-st="unset" data-k="${esc(k)}" aria-label="Remove filter">${I('x', 's12')}</button></span>`).join('');
  const win = `<button class="btn" data-st="win" aria-haspopup="dialog" aria-expanded="false">${I(ST.win.p === 'custom' ? 'calendar' : 'clock', 's14')}<span>${esc(stWinLabel())}</span>${I('chevron-down', 's14')}</button>`;
  return `<div class="toolbar">${win}<button class="iconbtn bd${chips ? ' on' : ''}" data-st="filter" aria-label="Filter" aria-haspopup="dialog" aria-expanded="false">${I('funnel')}</button><div class="stchips">${chips}</div></div>`;
}

const stTile = (icon, label, value, graph = '') =>
  `<div class="tile"><div class="tl">${I(icon, 's14')}${label}</div><div class="tv">${value}</div><div class="tg">${graph}</div></div>`;

const stColour = (k) => `var(--s-${k})`;
const stStack = (by, total) => `<span class="stack" style="width:100%">${STATS_STEPS.filter((k) => by[k]).map((k) => `<i style="width:${(by[k][0] / total) * 100}%;background:${stColour(k)}"></i>`).join('')}</span>`;
const stSegbar = (f, n = 16) => `<span class="segs bar">${Array.from({ length: n }, (_, i) => `<i${i < Math.round(f * n) ? ' class="g"' : ''}></i>`).join('')}</span>`;
const stLegend = (ks) => `<span class="lg">${ks.map((k) => `<span><i style="background:${stColour(k)}"></i>${k === 'wait' ? 'Waiting' : STEP_LABEL[k]}</span>`).join('')}</span>`;
const stDayLabel = (d) => { const [, m, dd] = d.split('-'); return `${PN_MON[+m - 1]} ${+dd}`; };
const stOpen = (id) => `data-act="open" data-id="${esc(id)}" role="button" tabindex="0"`;

function stTiles(F, days) {
  const maxLand = Math.max(1, ...days.map((d) => F.landDay[d] || 0));
  const maxL = Math.max(1, ...F.lead.map((x) => x.v));
  const dots = Array.from({ length: Math.min(F.fp[1], 12) }, (_, i) => `<i style="width:10px;height:10px;border-radius:2px;${i < F.fp[0] ? 'background:var(--done)' : 'border:1.5px solid var(--grey)'}"></i>`).join('');
  return [
    stTile('plane-landing', 'Landed', F.lands.length, days.map((d) => `<i style="flex:1;height:${((F.landDay[d] || 0) / maxLand) * 100}%;min-height:1px;background:${F.landDay[d] ? 'var(--done)' : 'var(--rule)'}"></i>`).join('')),
    stTile('clock', 'Lead time', F.med ? pnDur(F.med) : '—', `<span style="position:relative;flex:1;height:100%;border-bottom:1px solid var(--rule)">${F.lead.map((x) => `<i style="position:absolute;left:${(x.v / maxL) * 98}%;bottom:0;width:2px;height:${x.v === F.med ? 14 : 8}px;background:var(--blue)"></i>`).join('')}</span>`),
    stTile('play', 'Agent time', pnDur(F.agent), stStack(F.byStep, F.agent || 1)),
    stTile('git-fork', 'Parallelism', F.par ? `${F.par.toFixed(1)}×` : '—', `<span class="stack" style="width:100%;background:var(--rule);border-radius:4px"><i style="width:${Math.min(1, F.par / 4) * 100}%;background:var(--sec)"></i></span>`),
    stTile('circle-check', 'First-pass review', F.fp[1] ? `${F.fp[0]} of ${F.fp[1]}` : '—', dots),
    stTile('circle-help', 'Waiting on you', `${F.open} open`, F.longest ? `<span class="mono sec">longest ${pnDur(F.longest)}</span>` : ''),
  ].join('');
}

function stDayChart(F, days, steps) {
  const maxDay = Math.max(1, ...days.map((d) => Object.values(F.byDayStep[d] || {}).reduce((a, b) => a + b, 0)));
  const cols = days.map((d) => {
    const v = F.byDayStep[d] || {};
    return `<div class="c" data-tip="${stDayLabel(d)}\n${steps.map((k) => `${STEP_LABEL[k]} ${pnDur(v[k] || 0)}`).join('\n')}">${steps.filter((k) => v[k]).map((k) => `<i style="height:${(v[k] / maxDay) * 150}px;background:${stColour(k)}"></i>`).join('')}</div>`;
  }).join('');
  return `<div class="chart"><h3>Agent time per day${stLegend(steps)}</h3><div class="vb">${cols}</div><div class="vx">${days.map((d) => `<span>${stDayLabel(d)}</span>`).join('')}</div></div>`;
}

function stLeadChart(F, steps) {
  const maxL = Math.max(1, ...F.lead.map((x) => x.v));
  const rows = F.lead.map((x) => `<div class="hb" style="grid-template-columns:minmax(0,220px) minmax(0,1fr) 64px" ${stOpen(x.id)} data-tip="${esc(x.id)}\n${x.segs.map(([k, v]) => `${k === 'wait' ? 'Waiting' : STEP_LABEL[k]} ${pnDur(v)}`).join('\n')}"><span class="mono trunc">${esc(x.id)}</span><span class="stack" style="width:${(x.v / maxL) * 100}%">${x.segs.map(([k, v]) => `<i style="flex:${v} 0 0;background:${stColour(k)}"></i>`).join('')}</span><span class="v">${pnDur(x.v)}</span></div>`).join('');
  return `<div class="chart"><h3>Lead time per task${stLegend([...steps, 'wait'])}</h3><div class="cbody">${rows}</div></div>`;
}

function stSpecTable(E, F) {
  const on = stOn('sp:');
  const rows = E.meta.specs.filter((s) => !on.length || on.includes(s)).map((s) => {
    const n = E.nodes[s];
    const [d, t] = progress(n, E);
    const at = F.rs.filter((x) => specOf(x.r.node, E) === s).reduce((a, x) => a + x.e - x.s, 0);
    const ll = F.lead.filter((x) => specOf(x.id, E) === s).map((x) => x.v).sort((a, b) => a - b);
    const [w0, w1] = span(n, E);
    return `<tr class="click" ${stOpen(s)}><td><span class="spname">${SI(nodeState(n, E), 's14')}<span class="trunc">${esc(s)}</span></span></td><td>${stSegbar(t ? d / t : 0)}</td><td>${d} / ${t}</td><td>${at ? pnDur(at) : '—'}</td><td>${ll.length ? pnDur(ll[Math.floor((ll.length - 1) / 2)]) : '—'}</td><td>${w0 === w1 ? w0 : `${w0}–${w1}`}</td></tr>`;
  }).join('');
  return `<div class="chart"><h3>By spec</h3><table class="tbl"><colgroup><col style="width:30%"><col style="width:100px"><col><col><col><col></colgroup><tr><th></th><th></th><th>Landed</th><th>Agent time</th><th>Lead time</th><th>Waves</th></tr>${rows}</table></div>`;
}

function stHarnessTable(F) {
  const harn = Object.entries(F.byHarn);
  const maxH = Math.max(1, ...harn.map(([, h]) => h.t));
  const rows = harn.map(([h, x]) => `<tr><td><span class="run h-${esc(h)}">${esc(h)}</span></td><td>${[...x.tiers].map((t) => `<span class="ic sec" data-tip="${esc(t)}">${I(TIER_ICON[t], 's14')}</span>`).join(' ')}</td><td>${esc([...x.models].join(', ')) || '—'}</td><td>${x.n}</td><td><span class="hbar"><span class="stack"><i style="width:${(x.t / maxH) * 100}%;background:var(--h-${esc(h)}-fg)"></i></span>${pnDur(x.t)}</span></td></tr>`).join('');
  return `<div class="chart"><h3>By harness</h3><table class="tbl"><colgroup><col style="width:110px"><col style="width:80px"><col><col style="width:60px"><col style="width:36%"></colgroup><tr><th>Harness</th><th>Tiers</th><th>Models</th><th>Steps</th><th>Agent time</th></tr>${rows}</table></div>`;
}

function stSideCharts(F, days, steps) {
  const maxS = Math.max(1, ...steps.map((k) => F.byStep[k][0]));
  const maxLand = Math.max(1, ...days.map((d) => F.landDay[d] || 0));
  const tiers = ['light', 'standard', 'strong'].filter((t) => F.byTier[t]);
  const maxT = Math.max(1, ...tiers.map((t) => F.byTier[t][0]));
  const maxW = Math.max(1, ...F.waits.map((w) => w.v));
  const decIcon = (d) => (d.state === 'open' ? 'waiting' : d.state === 'withdrawn' ? 'withdrawn' : 'done');
  const landed = days.map((d) => `<div class="c" data-tip="${stDayLabel(d)}\n${F.landDay[d] || 0} landed">${F.landDay[d] ? `<i style="height:${(F.landDay[d] / maxLand) * 140}px;background:var(--done)"></i><b>${F.landDay[d]}</b>` : ''}</div>`).join('');
  return `<div class="chart"><h3>Where agent time goes</h3>${steps.map((k) => `<div class="hb" data-tip="${STEP_LABEL[k]}\n${pnDur(F.byStep[k][0])} over ${F.byStep[k][1]} steps"><span class="hlab">${SI(k, 's14', '')}${STEP_LABEL[k]}</span><span class="stack"><i style="width:${(F.byStep[k][0] / maxS) * 100}%;background:${stColour(k)}"></i></span><span class="v">${pnDur(F.byStep[k][0])}</span><span class="c">${F.byStep[k][1]}</span></div>`).join('')}</div>
   <div class="chart"><h3>Landed per day</h3><div class="vb">${landed}</div><div class="vx">${days.map((d) => `<span>${+d.slice(8)}</span>`).join('')}</div></div>
   <div class="chart"><h3>Longest waits</h3><div class="cbody">${F.waits.map((w) => `<div class="hb" style="grid-template-columns:16px minmax(0,1fr) minmax(0,1fr) 64px" ${stOpen(w.d.id)} data-tip="${esc(w.d.question)}">${SI(decIcon(w.d), 's14', '')}<span class="mono trunc">${esc(w.d.slug)}</span><span class="stack"><i style="width:${(w.v / maxW) * 100}%;background:${w.d.state === 'open' ? 'var(--needs)' : 'var(--grey)'}"></i></span><span class="v">${pnDur(w.v)}</span></div>`).join('') || '<span class="sec">—</span>'}</div></div>
   <div class="chart"><h3>By tier</h3>${tiers.map((t) => `<div class="hb"><span class="hlab">${I(TIER_ICON[t], 's14')}${t}</span><span class="stack"><i style="width:${(F.byTier[t][0] / maxT) * 100}%;background:var(--sec)"></i></span><span class="v">${pnDur(F.byTier[t][0])}</span><span class="c">${F.byTier[t][1]}</span></div>`).join('') || '<span class="sec">—</span>'}</div>`;
}

function renderStats(root) {
  const E = store.estate;
  const [from, to] = stRange(E);
  const F = figures({ from, to }, stFilters(), E);
  const bar = stToolbar(E);
  root.innerHTML = `<div class="page statspage" data-stats>${bar}${F.rs.length || F.lands.length ? stBody(E, F) : `<div class="stempty">${I('calendar', 's20')}<span>No steps from ${stDT(F.a)} to ${stDT(F.end)}</span></div>`}</div>`;
  const row = root.querySelector('.stchips');
  fitChips(row);
  root.querySelector('.page').addEventListener('click', stAct);
  root.querySelector('.page').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || (e.key === ' ' && e.target.matches('[role="button"]'))) stAct(e);
  });
}

function stBody(E, F) {
  const days = F.days.slice(-14);
  const steps = STATS_STEPS.filter((k) => F.byStep[k]);
  return `<div class="grid12">${stTiles(F, days)}</div><div class="cols2"><div>${stDayChart(F, days, steps)}${stLeadChart(F, steps)}${stSpecTable(E, F)}${stHarnessTable(F)}</div><div>${stSideCharts(F, days, steps)}</div></div>`;
}

// A redraw replaces the trigger a popover is anchored to.
function stRetarget(sel) {
  const trigger = document.querySelector(`#main ${sel}`);
  trigger.setAttribute('aria-expanded', 'true');
  POP.trigger = trigger;
}

function stAct(e) {
  const el = e.target.closest('[data-st], [data-act="open"]');
  if (!el) return;
  if (e.type === 'keydown') e.preventDefault();
  if (el.getAttribute('data-act') === 'open') return go({ item: el.getAttribute('data-id') });
  const what = el.getAttribute('data-st');
  if (what === 'unset') {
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
    const E = store.estate;
    const [from, to] = stRange(E);
    openWindowPicker(el, {
      current: ST.win.p,
      range: [from, to],
      onPreset: (p) => {
        ST.win = { p };
        draw();
        stRetarget('[data-st="win"]');
      },
      onApply: (a, b) => {
        ST.win = { p: 'custom', from: a, to: b };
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
.grid12{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:16px}
.tile{grid-column:span 2;height:112px;border:1px solid var(--border);border-radius:8px;padding:14px 16px;display:flex;flex-direction:column;gap:6px;min-width:0}
.tile .tl{color:var(--sec);font-weight:500;display:flex;align-items:center;gap:6px;font-size:12px}
.tile .tv{font:500 22px/1.1 JBM,monospace;letter-spacing:-.02em;white-space:nowrap}
.tile .tg{margin-top:auto;height:14px;display:flex;align-items:flex-end;gap:2px;min-width:0}
.chart{border:1px solid var(--border);border-radius:8px;padding:16px;min-width:0;display:flex;flex-direction:column}
.chart h3{margin:0 0 14px;font-size:13px;font-weight:500;display:flex;align-items:center;gap:12px}
.lg{margin-left:auto;display:flex;gap:12px;font-weight:400;color:var(--sec);font-size:12px}
.lg span{display:inline-flex;align-items:center;gap:5px}.lg i{width:10px;height:10px;border-radius:2px;display:inline-block}
.cbody{max-height:480px;overflow-y:auto}
.cols2{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:16px;margin-top:16px;align-items:start}
.cols2>div:first-child{grid-column:span 8}.cols2>div:last-child{grid-column:span 4}
.cols2>div{display:flex;flex-direction:column;gap:16px;min-width:0}
.hb{display:grid;grid-template-columns:minmax(0,150px) minmax(0,1fr) 64px 40px;gap:10px;align-items:center;height:26px}
.hb .v{text-align:right;font:500 12px JBM,monospace}.hb .c{text-align:right;font:12px JBM,monospace;color:var(--sec)}
.hb[data-act]{cursor:pointer}.hb[data-act]:hover{background:var(--alt)}
.hlab{display:flex;gap:6px;align-items:center}
.stack{display:flex;height:12px;gap:2px;min-width:0}
.stack i{height:100%;display:block;min-width:2px}
.stack i:last-child{border-radius:0 4px 4px 0}
.vb{display:flex;align-items:flex-end;gap:10px;height:170px;border-bottom:1px solid var(--border);padding:0 4px}
.vb .c{flex:1;display:flex;flex-direction:column-reverse;align-items:center;gap:2px;height:100%}
.vb .c i{width:min(32px,70%);display:block}
.vb .c i:last-of-type{border-radius:4px 4px 0 0}
.vb .c b{font:500 11px JBM,monospace;margin-bottom:2px}
.vx{display:flex;gap:10px;padding:6px 4px 0}.vx span{flex:1;min-width:0;overflow:hidden;text-align:center;font:11px JBM,monospace;color:var(--sec);white-space:nowrap}
.tbl{width:100%;border-collapse:collapse;table-layout:fixed}
.tbl th{font-weight:400;color:var(--sec);font-size:12px;text-align:left;padding:0 8px 8px}
.tbl td{padding:8px;border-top:1px solid var(--rule);font:12px JBM,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tbl td:first-child,.tbl th:first-child{padding-left:0}
.tbl tr.click{cursor:pointer}.tbl tr.click:hover td{background:var(--alt)}
.spname{display:flex;gap:8px;align-items:center;min-width:0}
.hbar{display:flex;gap:8px;align-items:center}.hbar .stack{flex:1}
.segs.bar i{width:4px;height:10px}.segs i.g{background:var(--done)}
@media (max-width:1100px){.tile{grid-column:span 4}.cols2>div:first-child,.cols2>div:last-child{grid-column:span 12}}
@media (max-width:700px){.tile{grid-column:span 6}.page.statspage{padding:16px}}
`;
if (document.head) {
  const style = document.createElement('style');
  style.id = 'stats-css';
  style.textContent = STATS_CSS;
  document.head.appendChild(style);
}

// A preset window ends at the clock, so it moves on between snapshots.
if (!window.STATIC_DATA) setInterval(() => { if (route.view === 'stats' && ST.win.p !== 'custom') draw(); }, 60000);
