const MAP_RH = 24;
const MAP_TOP = 64;
const MAP_GUT = 64;
const MAP_LANE = 112;
const MAP_BW = 104;
const MAP_STATES = [['waiting', 'Waiting on you'], ['held', 'Held'], ['running', 'Running'], ['ready', 'Ready'], ['blocked', 'Blocked'], ['failed', 'Failed'], ['stuck', 'No wave'], ['done', 'Done'], ['abandoned', 'Abandoned'], ['superseded', 'Superseded'], ['deferred', 'Deferred']];

// The view's own state outlives a redraw: `f` maps a filter key (`sp:`, `pl:`, `st:` plus a value)
// to true, `open` the landed specs shown expanded, `scroll` the map's [left, top].
const MAP = { depth: 'tasks', open: {}, f: {}, scroll: null, pick: null };

const mapBucket = (s) => (MDL_RUNNING.includes(s) || s.startsWith('queued') ? 'running' : s);
// The outline class of a node that blocks the selected task, by the kind of block; with a
// decision selected, of each node it holds, a merge it holds alone drawn as a merge edge.
const mapBlk = (id, E) => {
  const dec = E.decisions.find((d) => d.id === route.item);
  if (dec) return dec.holds.includes(id) ? ` bk bk-${dec.merge.includes(id) ? 'merge' : 'edge'}` : '';
  const hit = (E.nodes[route.item]?.blocked_by || []).find(([b]) => b === id);
  return hit ? ` bk bk-${hit[1]}` : '';
};
const mapOn = (pre) => Object.keys(MAP.f).filter((k) => MAP.f[k] && k.startsWith(pre)).map((k) => k.slice(pre.length));

function mapGroups(E) {
  const plans = Object.values(E.nodes).filter((n) => n.kind === 'plan').map((n) => n.id);
  return [
    ['Spec', E.meta.specs.map((s) => [`sp:${s}`, s])],
    ['Plan', plans.map((p) => [`pl:${p}`, p])],
    ['State', MAP_STATES.map(([k, l]) => [`st:${k}`, l, k === 'running' ? 'implement' : k])],
  ].filter(([, opts]) => opts.length);
}

function mapOwn(n, E) {
  return ownSteps(n, E)
    .map((row) => ({ row, st: stepRowState(row, E), span: [Math.min(...row.sched.map((x) => x[0] ?? Infinity)), Math.max(...row.sched.map((x) => x[0] ?? -Infinity))] }))
    .filter((r) => Number.isFinite(r.span[0]));
}

// A container's own steps run before its landing, so the marker sits at the landing's own wave, not at the wave its tasks alone put it.
const mapMergeAt = (g) => g.sched.find((x) => x[1] === 'merge')?.[0] ?? g.merge;

// Waves are rows, plans are columns. A landed or archived spec is one collapsed column until opened.
function mapColumns(E) {
  const [fsp, fpl, fst] = [mapOn('sp:'), mapOn('pl:'), mapOn('st:')];
  const own = (n) => fst.includes(mapBucket(nodeState(n, E)));
  const match = (t) => !fst.length || own(t);
  const rowMatch = (r) => !fst.length || fst.includes(mapBucket(r.st));
  const cols = [];
  let x = MAP_GUT + 16;
  const pack = (items) => {
    const ends = [];
    const blocks = [];
    [...items].sort((p, q) => p.span[0] - q.span[0] || q.span[1] - p.span[1]).forEach((it) => {
      const [a, b] = it.span;
      let l = ends.findIndex((e) => e < a);
      if (l < 0) {
        l = ends.length;
        ends.push(0);
      }
      ends[l] = b;
      blocks.push({ ...it, a, b, l });
    });
    return [blocks, Math.max(ends.length * MAP_LANE - 8, 150)];
  };
  for (const s of E.meta.specs.filter((id) => !fsp.length || fsp.includes(id))) {
    const sn = E.nodes[s];
    const done = specFinished(sn);
    if (done && !MAP.open[s]) {
      if ((!fst.length || own(sn) || mdlDescendants(s, E).some((d) => own(E.nodes[d]))) && (!fpl.length || sn.children.some((c) => fpl.includes(c)))) {
        cols.push({ spec: sn, collapsed: true, x, w: 132 });
        x += 148;
      }
      continue;
    }
    const plans = sn.children.map((c) => E.nodes[c]).filter((n) => n.kind === 'plan');
    let first = true;
    const groups = plans.map((g) => [g, false]);
    if (!plans.length) groups.push([sn, false]);
    else if (!fpl.length) groups.push([sn, true]);
    for (const [g, ownCol] of groups) {
      if (fpl.length && !fpl.includes(g.id)) continue;
      // A state filter on an end state names tasks `tasksOf` drops, so it draws them: the collapsed card counted them.
      const ts = ownCol ? [] : (fst.length ? mdlDescendants(g.id, E).map((d) => E.nodes[d]).filter((d) => d.kind === 'task') : tasksOf(g.id, E)).filter(match);
      const rows = mapOwn(g, E).filter(rowMatch);
      if (ownCol && !rows.length) continue;
      if (!ts.length && !rows.length && fst.length && !own(g)) continue;
      let w = 150;
      let blocks = [];
      if (MAP.depth === 'tasks') [blocks, w] = pack([...ts.map((t) => ({ t, span: mapSpan(t, E) })), ...rows.map((r) => ({ ...r }))]);
      cols.push({ spec: sn, g, x, w, blocks, first: first && !ownCol, done, ts, rows, own: ownCol });
      first = false;
      x += w + 24;
    }
    x += 8;
  }
  return { cols, W: x + 16 };
}

const mapClear = `<div class="empty">${I('funnel', 's20')}<span>Nothing matches these filters</span><button class="btn" data-act="clear">Clear filters</button></div>`;

function mapHead(c, E) {
  if (c.collapsed) {
    const [d, t] = progress(c.spec, E);
    return `<button class="mapcard tint-${nodeState(c.spec, E)}${mapBlk(c.spec.id, E)}" style="left:${c.x}px;width:${c.w}px" data-act="exp" data-id="${esc(c.spec.id)}" aria-expanded="false" data-tip="${esc(c.spec.title)}"><span class="mapcardid">${SI(nodeState(c.spec, E), 's14')}<span class="mono trunc">${esc(c.spec.id)}</span></span><span class="mono sec">${d}/${t}</span></button>`;
  }
  const g = c.g;
  const [d, t] = progress(g, E);
  let out = '';
  if (c.first) {
    out += `<button class="mapspec mono sec trunc" style="left:${c.x}px;max-width:${Math.max(c.w, 320)}px" data-act="${c.done ? 'exp' : 'open'}" data-id="${esc(c.spec.id)}"${c.done ? ' aria-expanded="true"' : ''}>${c.done ? I('chevron-down', 's12') : ''}${esc(c.spec.id)}</button>`;
  }
  return `${out}<button class="mapplan${mapBlk(g.id, E)}" style="left:${c.x}px;width:${c.w}px" data-act="open" data-id="${esc(g.id)}" data-tip="${esc(g.title)}">${SI(nodeState(g, E), 's14')}<span class="mono trunc">${esc(g.kind === 'spec' ? g.id : rel(g.id, c.spec.id))}</span><span class="mono sec">${d}/${t}</span></button>`;
}

function mapStepBlock(b) {
  const { row, st } = b;
  const sel = route.item === row.of && (!MAP.pick || MAP.pick.item !== row.of || MAP.pick.row === row.id);
  const cells = row.sched.map(([w, k, s], i) => (w == null ? '' : `<span class="mapcell${s === 'planned' ? ' planned' : ''}" style="top:${(w - b.a) * MAP_RH}px;color:${s === 'planned' ? 'var(--sec)' : `var(--s-${k})`}">${I(STATE_ICON[k], 's14')}${i === 0 ? `<span class="mono trunc">${esc(rel(row.id, row.of))}</span>` : ''}</span>`)).join('');
  return `<button class="blk stepblk tint-${stateKey(st)}${sel ? ' sel' : ''}" style="left:__LEFT__px;top:${MAP_TOP + (b.a - 1) * MAP_RH + 1}px;width:${MAP_BW}px;height:${(b.b - b.a + 1) * MAP_RH - 2}px" data-act="open" data-id="${esc(row.of)}" data-step="${esc(row.step)}" data-row="${esc(row.id)}" aria-label="${esc(row.id)}" data-tip="${esc(row.id)}">${cells}</button>`;
}

function mapBody(c, E) {
  if (c.collapsed) return '';
  const g = c.g;
  const NOWW = E.meta.wave;
  const ownWaves = c.rows.flatMap((r) => r.span);
  const a = c.own ? Math.min(...ownWaves) : Math.min(mapSpan(g, E)[0], ...ownWaves);
  const mAt = mapMergeAt(g);
  let out = '';
  if (mAt) {
    out += `<div class="mapmerge" style="left:${c.x}px;top:${MAP_TOP + (mAt - 1) * MAP_RH}px;width:${c.w}px" data-tip="merges at wave ${mAt}">${I('plane-landing', 's14')}<span class="mono">${mAt}</span></div>`;
  }
  if (MAP.depth === 'plans') {
    const st = stateKey(nodeState(g, E));
    const end = mAt ?? a;
    out += `<button class="blk tint-${st}${route.item === g.id ? ' sel' : ''}" style="left:${c.x}px;top:${MAP_TOP + (a - 1) * MAP_RH + 2}px;width:${c.w}px;height:${Math.max(1, end - a) * MAP_RH - 4}px" data-act="open" data-id="${esc(g.id)}" aria-label="${esc(g.id)}"></button>`;
    const byWave = {};
    c.ts.forEach((t) => {
      if (stuckSched(t)) return;
      t.sched.forEach(([w, k]) => (byWave[w] = byWave[w] || new Set()).add(k));
    });
    c.rows.forEach((r) => r.row.sched.forEach(([w, k]) => w != null && (byWave[w] = byWave[w] || new Set()).add(k)));
    if (c.ts.some(stuckSched)) {
      out += `<div class="mapwave" style="left:${c.x + 8}px;top:${MAP_TOP + E.meta.total * MAP_RH + 5}px"><span class="ic st-stuck">${I(STATE_ICON.stuck, 's14')}</span></div>`;
    }
    Object.entries(byWave).forEach(([w, ks]) => {
      const colour = (k) => (+w < NOWW ? `var(--s-${k})` : +w === NOWW ? 'var(--blue)' : 'var(--grey)');
      out += `<div class="mapwave" style="left:${c.x + 8}px;top:${MAP_TOP + (w - 1) * MAP_RH + 5}px">${[...ks].map((k) => `<span class="ic" style="color:${colour(k)}">${I(STATE_ICON[k], 's14')}</span>`).join('')}</div>`;
    });
    return out;
  }
  for (const b of c.blocks) {
    if (b.row) {
      out += mapStepBlock(b).replace('__LEFT__', c.x + b.l * MAP_LANE);
      continue;
    }
    const t = b.t;
    let band = false;
    const cells = t.sched.map(([w, k, s], i) => {
      const id = i === 0 ? `<span class="mono trunc">${esc(rel(t.id, t.parent))}</span>` : '';
      if (w == null) {
        if (band) return '';
        band = true;
        return `<span class="mapcell" style="top:${(E.meta.total + 1 - b.a) * MAP_RH}px"><span class="ic st-stuck">${I(STATE_ICON.stuck, 's14')}</span>${id}</span>`;
      }
      return `<span class="mapcell" style="top:${(w - b.a) * MAP_RH}px;color:${s === 'planned' ? 'var(--sec)' : `var(--s-${k})`}">${I(STATE_ICON[k], 's14')}${id}</span>`;
    }).join('');
    out += `<button class="blk tint-${stateKey(taskState(t, E))}${route.item === t.id ? ' sel' : ''}${mapBlk(t.id, E)}" style="left:${c.x + b.l * MAP_LANE}px;top:${MAP_TOP + (b.a - 1) * MAP_RH + 1}px;width:${MAP_BW}px;height:${(b.b - b.a + 1) * MAP_RH - 2}px" data-act="open" data-id="${esc(t.id)}" aria-label="${esc(t.id)}" data-tip="${esc(t.id)}\n${esc(t.title)}">${cells}</button>`;
  }
  return out;
}

function mapCanvas(E) {
  const { cols, W } = mapColumns(E);
  if (!cols.length) return mapClear;
  const NOWW = E.meta.wave;
  const band = Object.values(E.nodes).some(stuckSched);
  const H = MAP_TOP + (E.meta.total + (band ? 1 : 0)) * MAP_RH + 24;
  let bg = '';
  let gut = '';
  for (let i = 0; i < E.meta.total; i++) {
    const w = i + 1;
    const fill = w === NOWW ? 'var(--sel)' : w % 2 ? '#fff' : 'var(--alt)';
    bg += `<div class="maprow" style="top:${MAP_TOP + i * MAP_RH}px;width:${W}px;background:${fill}"></div>`;
    gut += `<div class="mono mapwn${w === NOWW ? '' : ' sec'}" style="top:${MAP_TOP + i * MAP_RH}px;background:${fill}">${w === NOWW ? `<b>now ${w}</b>` : w}</div>`;
  }
  if (band) {
    const top = MAP_TOP + E.meta.total * MAP_RH;
    bg += `<div class="maprow" style="top:${top}px;width:${W}px;background:#FCEDEC"></div>`;
    gut += `<div class="mono mapwn" style="top:${top}px;background:#FCEDEC" data-tip="no wave"><span class="ic st-stuck" role="img" aria-label="No wave">${I(STATE_ICON.stuck, 's14')}</span></div>`;
  }
  return `<div class="mapcanvas" style="width:${W}px;height:${H}px">${bg}${cols.map((c) => mapBody(c, E)).join('')}
    <div id="mhead" style="width:${W}px">${cols.map((c) => mapHead(c, E)).join('')}</div>
    <div id="mgut" style="height:${H}px">${gut}</div><div id="mcorner"></div></div>`;
}

function mapChips(E) {
  const labels = {};
  mapGroups(E).forEach(([g, opts]) => opts.forEach(([k, l]) => (labels[k] = [g, l])));
  return Object.keys(MAP.f).filter((k) => MAP.f[k] && labels[k]).map((k) => `<span class="chip filt"><span class="sec">${esc(labels[k][0])}</span><span>${esc(labels[k][1])}</span><button data-act="unset" data-k="${esc(k)}" aria-label="Remove filter">${I('x', 's12')}</button></span>`).join('');
}

function mapPaint(root) {
  const E = store.estate;
  const map = root.querySelector('#map');
  const old = root.querySelector('.mapchips');
  const row = document.createElement('div');
  row.className = 'mapchips';
  row.innerHTML = mapChips(E);
  old.replaceWith(row);
  fitChips(row);
  root.querySelector('[data-act="filter"]').classList.toggle('on', Object.values(MAP.f).some(Boolean));
  root.querySelectorAll('[data-act="depth"]').forEach((b) => {
    const on = b.getAttribute('data-k') === MAP.depth;
    b.classList.toggle('on', on);
    b.setAttribute('aria-checked', on);
  });
  map.innerHTML = mapCanvas(E);
  const [left, top] = MAP.scroll || [0, Math.max(0, (E.meta.wave - 5) * MAP_RH)];
  map.scrollLeft = left;
  map.scrollTop = top;
  mapPin(map);
}

// The header and the wave gutter stay in view by following the scroll offset.
function mapPin(map) {
  const head = map.querySelector('#mhead');
  if (!head) return;
  head.style.transform = `translateY(${map.scrollTop}px)`;
  map.querySelector('#mgut').style.transform = `translateX(${map.scrollLeft}px)`;
  map.querySelector('#mcorner').style.transform = `translate(${map.scrollLeft}px,${map.scrollTop}px)`;
}

function renderMap(root) {
  const seg = ['plans', 'tasks'].map((k) => `<button role="radio" data-act="depth" data-k="${k}">${k === 'plans' ? 'Plans' : 'Tasks'}</button>`).join('');
  root.innerHTML = `<div class="page mappage"><div class="toolbar"><div class="seg" role="radiogroup" aria-label="Depth">${seg}</div>
    <button class="iconbtn bd" data-act="filter" aria-label="Filter" aria-haspopup="dialog" aria-expanded="false">${I('funnel')}</button><div class="mapchips"></div></div></div><div id="map"></div>`;
  const map = root.querySelector('#map');
  map.addEventListener('scroll', () => {
    MAP.scroll = [map.scrollLeft, map.scrollTop];
    mapPin(map);
  });
  const act = (e) => {
    if (e.type === 'keydown' && e.key !== 'Enter') return;
    const el = e.target.closest('[data-act]');
    if (!el) return;
    if (e.type === 'keydown') e.preventDefault();
    const [what, id, k] = [el.getAttribute('data-act'), el.getAttribute('data-id'), el.getAttribute('data-k')];
    if (what === 'open') {
      MAP.pick = el.hasAttribute('data-row') ? { item: id, row: el.getAttribute('data-row') } : null;
      go({ item: id });
    } else if (what === 'depth') MAP.depth = k;
    else if (what === 'unset') delete MAP.f[k];
    else if (what === 'clear') Object.keys(MAP.f).forEach((key) => delete MAP.f[key]);
    else if (what === 'exp') MAP.open[id] = !MAP.open[id];
    else if (what === 'filter') {
      openFilter(el, {
        groups: mapGroups(store.estate),
        on: MAP.f,
        onToggle: (key, checked) => {
          MAP.f[key] = checked;
          mapPaint(root);
        },
        onClear: () => {
          Object.keys(MAP.f).forEach((key) => delete MAP.f[key]);
          mapPaint(root);
        },
      });
      return;
    }
    if (what === 'open') return;
    mapPaint(root);
    if (what === 'exp') root.querySelector(`[data-act="exp"][data-id="${id}"]`)?.focus();
  };
  root.querySelectorAll('.toolbar, #map').forEach((el) => {
    el.addEventListener('click', act);
    el.addEventListener('keydown', act);
  });
  mapPaint(root);
}

// Chips cut by `+N` live in a popover outside the page, so their remove buttons answer here.
document.addEventListener('click', (e) => {
  const b = e.target.closest?.('.chiplist [data-act="unset"]');
  if (b && route.view === 'map') {
    delete MAP.f[b.getAttribute('data-k')];
    draw();
  }
});

const MAP_CSS = `
.page{padding:20px 32px 32px}
.mappage{padding-bottom:0}
.toolbar{display:flex;align-items:center;gap:8px;height:32px;margin-bottom:16px}
.seg{display:inline-flex;border:1px solid var(--border);border-radius:6px;padding:2px;gap:2px;flex:none}
.seg button{height:26px;padding:0 10px;border-radius:4px;color:var(--sec);font-weight:500}
.seg button.on{background:var(--rule);color:var(--text)}
.iconbtn.on{background:var(--sel);color:var(--blue)}
.iconbtn.bd{border:1px solid var(--border);width:32px;height:32px}
.iconbtn.bd:not(.on){background:var(--bg)}
#map{position:relative;overflow:auto;height:calc(100vh - var(--top) - 84px);margin-bottom:16px;background:var(--bg);border:1px solid var(--border);border-radius:12px}
#map .empty{padding:48px 0;text-align:center;color:var(--sec);display:flex;flex-direction:column;align-items:center;gap:12px}
.mapchips{flex:1;min-width:0;display:flex;gap:6px;align-items:center;overflow:hidden}
.chip.filt{font-family:Geist,system-ui,sans-serif;background:var(--sel);border-color:#C5D5F5}
.chip.filt button{display:inline-grid;place-items:center;color:var(--sec)}
.chip.filt button:hover{color:var(--text)}
.mapcanvas{position:relative}
.maprow{position:absolute;left:0;height:${MAP_RH}px}
.mapwn{position:absolute;left:0;height:${MAP_RH}px;width:${MAP_GUT}px;display:flex;align-items:center;justify-content:flex-end;padding-right:10px}
.mapwn b{color:var(--blue);font-weight:500}
#mhead{position:absolute;left:0;top:0;height:${MAP_TOP}px;background:#fff;z-index:5;border-bottom:1px solid var(--border)}
#mgut{position:absolute;left:0;top:0;width:${MAP_GUT}px;background:#fff;z-index:4;border-right:1px solid var(--rule)}
#mcorner{position:absolute;left:0;top:0;width:${MAP_GUT}px;height:${MAP_TOP}px;background:#fff;z-index:6;border-bottom:1px solid var(--border)}
.mapspec{position:absolute;top:4px;font-size:11px;display:flex;gap:4px;align-items:center}
.mapplan{position:absolute;top:22px;height:36px;display:flex;align-items:center;gap:6px;overflow:hidden;white-space:nowrap}
.mapplan .trunc{font-weight:500}
.mapcard{position:absolute;top:8px;height:50px;border:1px solid var(--border);border-radius:6px;padding:6px 8px}
.mapcardid{display:flex;gap:6px;align-items:center}
.mapcard>.sec{display:block;margin-top:2px}
.mapmerge{position:absolute;height:${MAP_RH}px;border-top:2px solid var(--done);display:flex;align-items:center;justify-content:flex-end;gap:4px;padding-right:4px;color:var(--done);z-index:1}
.mapmerge .mono{font-size:11px}
.mapwave{position:absolute;display:flex;gap:3px;pointer-events:none}
.blk{position:absolute;display:block;padding:0;border-radius:6px;border:1px solid rgba(27,31,35,.08);overflow:hidden;cursor:pointer}
.blk:hover{border-color:rgba(27,31,35,.35)}
.blk.sel{outline:2px solid var(--blue);outline-offset:1px}
.bk-edge{outline:2px solid var(--needs)}
.bk-inherited{outline:2px dashed var(--needs)}
.bk-overlap{outline:2px dotted var(--needs)}
.bk-children{outline:2px dashed var(--needs)}
.bk-chain{outline:2px dashed var(--held)}
.bk-merge{outline:3px double var(--needs)}
.bk-released{outline:2px dotted var(--red)}
.bk-closes{outline:2px solid var(--red);box-shadow:0 0 0 4px var(--bg),0 0 0 6px var(--red)}
.mapplan.bk,.mapcard.bk{outline-offset:-2px}
.mapcell{position:absolute;left:6px;right:4px;height:${MAP_RH}px;display:flex;align-items:center;gap:5px}
.mapcell .mono{color:var(--text)}
.tint-done{background:#E9F5EE}.tint-abandoned,.tint-superseded,.tint-deferred{background:#F1F2F4}.tint-merge,.tint-wait-merge{background:#F7EEF5}.tint-review{background:#E6F4F2}.tint-implement{background:#EEF3FC}
.stepblk{border-style:dashed;border-color:rgba(27,31,35,.3)}
.tint-pending{background:#fff;border-color:var(--border)}
.tint-held{background:#F3EEFB}.tint-stuck{background:repeating-linear-gradient(135deg,#fff 0 6px,#FCEDEC 6px 12px);border-color:var(--red)}.tint-waiting{background:#FDF1EA}.tint-fix{background:#FBF1E6}.tint-failed{background:#FCEDEC}.tint-blocked,.tint-ready,.tint-queued{background:#fff;border-color:var(--border)}
`;
if (document.head) {
  const style = document.createElement('style');
  style.id = 'map-css';
  style.textContent = MAP_CSS;
  document.head.appendChild(style);
}
