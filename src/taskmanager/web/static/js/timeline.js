const TL_LABW = 200;
const TL_ROW = 28;
const TL_HEAD = 44;
const TL_BUCKETS = 24;
const TL_ZOOM_MAX = 96;
const TL_TYPES = [['steps', 'Steps', 'play'], ['merges', 'Merges', 'plane-landing'], ['decisions', 'Decisions', 'circle-help'], ['findings', 'Findings', 'flag'], ['checks', 'Checks', 'circle-check'], ['notes', 'Notes', 'message-square-text'], ['edits', 'Edits', 'pencil']];

// The view's own state outlives a redraw: `win` is a preset key or a custom range, `f` maps a
// filter key (`sp:`, `pl:`, `e:`, `h:`, `k:` plus a value) to true, `zoom` the canvas width as a
// multiple of its viewport, `left` and `top` the canvas scroll, `listTop` the event list's, `asked`
// the window frame last handed to the store.
const TL = { win: { p: '1d' }, f: {}, zoom: 1, left: null, top: 0, listTop: 0, asked: null };

const tlOn = (pre) => Object.keys(TL.f).filter((k) => TL.f[k] && k.startsWith(pre)).map((k) => k.slice(pre.length));
const tlFilters = () => ({ sp: tlOn('sp:'), pl: tlOn('pl:'), h: tlOn('h:'), k: tlOn('k:') });
const tlD = (t) => `${PN_MON[new Date(t).getMonth()]} ${new Date(t).getDate()}`;

function tlRange() {
  const w = winResolve(TL.win, store.now());
  return [w.from, w.to];
}

function tlGroups(E) {
  const plans = Object.values(E.nodes).filter((n) => n.kind === 'plan').map((n) => n.id);
  const harnesses = [...new Set(E.runs.map((r) => r.harness).filter(Boolean))].sort();
  return [
    ['Spec', E.meta.specs.map((s) => [`sp:${s}`, s])],
    ['Plan', plans.map((p) => [`pl:${p}`, p])],
    ['Event type', TL_TYPES.map(([k, l, ic]) => [`e:${k}`, l, null, ic])],
    ['Harness', harnesses.map((h) => [`h:${h}`, h])],
    ['Step', MDL_STEPS.map((k) => [`k:${k}`, STEP_LABEL[k], k])],
  ].filter(([, opts]) => opts.length);
}

// Event types and specs are the server's to filter; the rest need the run or the plan, which the
// event rows carry only by id.
function tlAsk() {
  const [from, to] = tlRange();
  const fixed = TL.win.p === 'custom' && !TL.win.live;
  const frame = { from: new Date(from).toISOString(), to: fixed ? new Date(to).toISOString() : null, types: tlOn('e:'), specs: tlOn('sp:') };
  // A live window's `from` moves with the clock; keying on it would ask again on every draw.
  const key = JSON.stringify([fixed ? [from, to] : TL.win.p === 'custom' ? TL.win.text : TL.win.p, frame.types, frame.specs]);
  if (TL.asked === key) return;
  TL.asked = key;
  store.setWindow('timeline', frame);
}

function tlEvents(E, events) {
  const { pl, h, k } = tlFilters();
  const runMatch = mdlRunMatch(tlFilters(), E);
  const runs = new Map(E.runs.map((r) => [r.id, r]));
  return events.filter((e) => {
    if (pl.length && !(E.nodes[e.node] && [e.node, ...ancestors(e.node, E)].some((a) => pl.includes(a)))) return false;
    if (h.length || k.length) {
      const r = e.run && runs.get(e.run);
      return !!r && runMatch(mdlRun(r));
    }
    return true;
  });
}

const tlTile = (icon, label, val, graph) => `<div class="tile"><div class="tl">${I(icon, 's14')}${label}</div><div class="tv">${val}</div><div class="tg">${graph}</div></div>`;

function tlStepBar(by, total) {
  return `<span class="stack" style="width:100%">${MDL_STEPS.filter((k) => by[k]).map((k) => `<i style="width:${(by[k][0] / total) * 100}%;background:var(--s-${k})"></i>`).join('')}</span>`;
}

function tlTiles(F) {
  const bw = (F.end - F.a) / TL_BUCKETS;
  const bk = Array(TL_BUCKETS).fill(0);
  if (bw > 0) {
    F.rs.forEach((x) => {
      for (let i = 0; i < TL_BUCKETS; i++) {
        const s = F.a + bw * i;
        bk[i] += Math.max(0, Math.min(s + bw, x.e) - Math.max(s, x.s)) / bw;
      }
    });
  }
  const top = Math.max(1, ...bk);
  const idle = `<span class="stack" style="width:100%;background:var(--rule);border-radius:4px"><i style="width:${(F.idle / (F.end - F.a || 1)) * 100}%;background:var(--sec)"></i></span>`;
  const par = bk.map((v) => `<i style="flex:1;height:${(v / top) * 100}%;min-height:1px;background:var(--blue)"></i>`).join('');
  return `<div class="tiles3">${tlTile('play', 'Agent time', pnDur(F.agent), tlStepBar(F.byStep, F.agent || 1))}${tlTile('clock', 'Idle', pnDur(F.idle), idle)}${tlTile('git-fork', 'Parallelism', F.par ? `${F.par.toFixed(1)}×` : '—', par)}</div>`;
}

function tlLeft(E, F) {
  const w = store.windows.timeline || { events: [], total: 0 };
  // The server's window was asked once with the `from` of that moment, and event ops keep adding
  // to it; the range drawn moves on with the clock.
  const inRange = w.events.filter((e) => Date.parse(e.t) >= F.a);
  const evs = tlEvents(E, inRange);
  const narrowed = evs.length !== w.events.length;
  const n = narrowed ? evs.length : w.total;
  const rows = evs.map((e) => pnEventRow(e, true)).join('');
  const empty = `<div class="empty">${I('calendar', 's20')}<span>No events from ${pnDT(F.a)} to ${pnDT(F.end)}</span></div>`;
  return `${tlTiles(F)}<div class="lh">Events${n ? `<span class="n">${n}</span>` : ''}</div><div class="lb">${rows || empty}</div>`;
}

function tlChips(E) {
  const labels = {};
  tlGroups(E).forEach(([g, opts]) => opts.forEach(([k, l]) => (labels[k] = [g, l])));
  return Object.keys(TL.f).filter((k) => TL.f[k] && labels[k]).map((k) => `<span class="chip filt"><span class="sec">${esc(labels[k][0])}</span><span>${esc(labels[k][1])}</span><button data-act="unset" data-k="${esc(k)}" aria-label="Remove filter">${I('x', 's12')}</button></span>`).join('');
}

function tlSelected() {
  if (!route.item) return null;
  const e = (store.windows.timeline?.events || []).find((x) => x.id === route.item) || PN.events[route.item];
  return e || null;
}

function tlTicks(T0, T1, px, X) {
  const step = [5, 10, 15, 30, 60, 120, 240, 480, 720, 1440, 2880].find((s) => s * 60000 * px >= 90) || 10080;
  let out = '';
  for (let t = Math.ceil(T0 / (step * 60000)) * step * 60000; t <= T1; t += step * 60000) {
    const d = new Date(t);
    out += `<span style="left:${X(t)}px;top:6px;transform:translateX(-50%)">${step >= 1440 || (d.getHours() === 0 && d.getMinutes() === 0) ? tlD(t) : pnT(t)}</span>`;
  }
  return out;
}

// A merge bar's inner band: one segment per phase of its node's landings that overlaps it, and one
// for the stretch a phase left parked, in the map's colours. Each landing adds its times to the tip.
function tlBand(r, e, l, X, [T0, T1], NOW, lands) {
  const mine = lands.filter((x) => x.node === r.node && x.s !== null && x.s < e && (x.e ?? NOW) > r.s);
  if (r.step !== 'merge' || !mine.length) return ['', ''];
  const seg = (s, t, colour) => {
    const a = Math.max(s, r.s, T0);
    const b = Math.min(t, e, T1);
    return b > a ? `<i class="band" style="left:${X(a) - l}px;width:${Math.max(1, X(b) - X(a))}px;background:${colour}"></i>` : '';
  };
  const html = mine.map((x) => x.phases.map((p, i) => seg(p.s, p.e ?? (x.state === 'running' ? NOW : p.s), lkStep(p.k)[1]) + (p.outcome === 'needs_agent' && p.e !== null ? seg(p.e, x.phases[i + 1]?.s ?? x.e ?? NOW, lkStep('parked')[1]) : '')).join('')).join('');
  const tip = mine.map((x) => `\n${x.id}  ${lkState(x.state)[2]}\n${[['active', x.active], ['gate', x.gate], ['parked', x.parked]].filter(([, v]) => v !== null).map(([k, v]) => `${LANDK.lab[k]} ${stDurS(v)}`).join('  ')}`).join('');
  return [html, tip];
}

function tlBar(r, X, [T0, T1], NOW, selRun, lands) {
  const e = r.e ?? NOW;
  const l = X(Math.max(r.s, T0));
  const w = Math.max(3, X(Math.min(e, T1)) - l);
  const open = r.end ? r.end_ev : r.start_ev;
  const [band, landTip] = tlBand(r, e, l, X, [T0, T1], NOW, lands);
  const tip = `${r.node}\n${STEP_LABEL[r.step]}${r.round > 1 ? ` round ${r.round}` : ''}${r.wave ? `  wave ${r.wave}` : ''}\n${r.harness || ''}${r.model ? ` ${r.model}` : ''}\n${pnT(r.s)}–${r.e ? pnT(r.e) : 'now'}  ${pnDur(e - r.s)}${landTip}`;
  const colour = r.outcome === 'held' ? 'var(--held)' : `var(--s-${r.step})`;
  return `<button class="sp${r.e ? '' : ' run'}${r === selRun ? ' sel' : ''}" style="left:${l}px;width:${w}px;background-color:${colour}" data-act="open" data-id="${esc(open)}" aria-label="${esc(`${r.node} ${STEP_LABEL[r.step]}`)}" data-tip="${esc(tip)}">${band}</button>`;
}

function tlLaneHtml(L, i, ctx) {
  const { E, rs, X, range, NOW, sel, selRun, W, lands } = ctx;
  let agg = '';
  if (L.grp) {
    const ids = new Set(tasksOf(L.id, E).map((t) => t.id));
    const merged = [];
    rs.filter((r) => ids.has(r.node)).map((r) => [r.s, r.e ?? NOW]).sort((a, b) => a[0] - b[0]).forEach(([s, e]) => {
      const last = merged[merged.length - 1];
      if (last && s <= last[1]) last[1] = Math.max(last[1], e);
      else merged.push([s, e]);
    });
    agg = merged.map(([s, e]) => `<div class="sp agg" style="left:${X(Math.max(s, range[0]))}px;width:${Math.max(2, X(Math.min(e, range[1])) - X(Math.max(s, range[0])))}px"></div>`).join('');
  }
  if (L.of) {
    const lit = selRun && selRun.node === L.of && selRun.step === L.step;
    return `<div class="lane step${lit ? ' sel' : ''}" data-of="${esc(L.of)}" data-step="${esc(L.step)}" style="top:${TL_HEAD + i * TL_ROW}px;width:${TL_LABW + W}px"><div class="ll" style="padding-left:${12 + L.depth * 14}px"><span class="ic" style="color:var(--s-${L.step})">${I(STATE_ICON[L.step], 's12')}</span><button class="trunc" data-act="open" data-id="${esc(L.of)}" data-tip="${esc(`${L.id}\n${E.nodes[L.of].title}`)}">${esc(rel(L.id, L.of))}</button></div>${L.runs.map((r) => tlBar(r, X, range, NOW, selRun, lands)).join('')}</div>`;
  }
  const n = E.nodes[L.id];
  const own = selRun && selRun.node === L.id && L.grp && OWN_STEPS.includes(selRun.step);
  return `<div class="lane${L.grp ? ' grp' : ''}${sel && sel.node === L.id && !own ? ' sel' : ''}" style="top:${TL_HEAD + i * TL_ROW}px;width:${TL_LABW + W}px"><div class="ll" style="padding-left:${12 + L.depth * 14}px"><button class="trunc" data-act="open" data-id="${esc(L.id)}" data-tip="${esc(`${L.id}\n${n.title}`)}">${esc(rel(L.id, n.parent))}</button></div>${agg}${L.runs.map((r) => tlBar(r, X, range, NOW, selRun, lands)).join('')}</div>`;
}

// Zoom only stretches the canvas, so the figures never read it.
function tlCanvas(root, keep) {
  const E = store.estate;
  const [T0, T1] = tlRange();
  const NOW = store.now();
  const sc = root.querySelector('#tscroll');
  const br = root.querySelector('#tbrush');
  const F = figures({ from: T0, to: T1 }, tlFilters(), E);
  const { lanes: ls, rs } = lanes({ from: T0, to: T1 }, tlFilters(), E);
  if (!ls.length) {
    sc.innerHTML = `<div class="empty">${I('calendar', 's20')}<span>No steps from ${pnDT(F.a)} to ${pnDT(F.end)}</span></div>`;
    br.innerHTML = '';
    return;
  }
  const vw = sc.clientWidth - TL_LABW;
  const W = vw * TL.zoom;
  const px = W / (T1 - T0);
  const X = (t) => TL_LABW + (t - T0) * px;
  const first = {};
  rs.forEach((r) => {
    if (r.wave && (!first[r.wave] || r.s < first[r.wave])) first[r.wave] = r.s;
  });
  let lastX = -99;
  const waves = Object.entries(first).sort((a, b) => a[1] - b[1]).filter(([, t]) => t >= T0 && t <= T1);
  const marks = waves.map(([, t]) => `<div class="wmark" style="left:${X(t)}px"></div>`).join('');
  const labels = waves.filter(([, t]) => {
    const ok = X(t) - lastX >= 34;
    if (ok) lastX = X(t);
    return ok;
  }).map(([w, t]) => `<span style="left:${X(t) + 2}px;top:25px;color:var(--blue)" data-tip="wave ${w} starts ${pnDT(t)}">${I('waves', 's12')}${w}</span>`).join('');
  const sel = tlSelected();
  const selT = sel ? Date.parse(sel.t) : null;
  const selRun = sel && sel.run ? rs.find((r) => r.id === sel.run) : null;
  const lands = E.merges.map((l) => mdlLanding(l, NOW));
  const ctx = { E, rs, X, range: [T0, T1], NOW, sel, selRun, W, lands };
  sc.innerHTML = `<div class="tlsheet" style="width:${TL_LABW + W}px;height:${TL_HEAD + ls.length * TL_ROW}px"><div class="taxis" style="width:${TL_LABW + W}px">${tlTicks(T0, T1, px, X)}${labels}</div>${marks}${NOW >= T0 && NOW <= T1 ? `<div class="nowline" style="left:${X(NOW)}px"></div>` : ''}${sel && selT >= T0 && selT <= T1 ? `<div class="selline" style="left:${X(selT)}px"></div>` : ''}${ls.map((L, i) => tlLaneHtml(L, i, ctx)).join('')}</div>`;
  if (keep && TL.left != null) sc.scrollLeft = TL.left;
  else if (TL.zoom > 1) sc.scrollLeft = sc.scrollWidth;
  if (keep) sc.scrollTop = TL.top;
  if (sel && selT >= T0 && selT <= T1) {
    const x = X(selT);
    const panel = document.getElementById('panel');
    const cover = route.item ? Math.max(0, panel.getBoundingClientRect().right - sc.getBoundingClientRect().left) : 0;
    if (x < sc.scrollLeft + cover + TL_LABW + 24 || x > sc.scrollLeft + sc.clientWidth - 40) sc.scrollLeft = Math.max(0, x - cover - TL_LABW - (sc.clientWidth - cover - TL_LABW) / 2);
  }
  tlBrush(root, sc, br, { ls, T0, T1, NOW });
}

function tlBrush(root, sc, br, { ls, T0, T1, NOW }) {
  const bw = br.clientWidth;
  const bx = (t) => ((t - T0) / (T1 - T0)) * bw;
  const every = [60, 180, 360, 720, 1440, 2880, 10080].find((s) => ((s * 60000) / (T1 - T0)) * bw >= 70) || 20160;
  let ticks = '';
  for (let t = Math.ceil(T0 / (every * 60000)) * every * 60000; t <= T1; t += every * 60000) ticks += `<span class="bx" style="left:${bx(t)}px">${every >= 1440 ? tlD(t) : pnT(t)}</span>`;
  const tasks = ls.filter((l) => !l.grp);
  const mini = tasks.map((L, i) => L.runs.map((r) => `<i style="left:${bx(Math.max(r.s, T0))}px;width:${Math.max(1, bx(Math.min(r.e ?? NOW, T1)) - bx(Math.max(r.s, T0)))}px;top:${i * (TL_ROW / tasks.length)}px;height:${Math.max(1, TL_ROW / tasks.length - 0.5)}px;background:var(--s-${r.step})"></i>`).join('')).join('');
  br.innerHTML = `<div class="mini">${mini}</div>${ticks}<div class="win" role="slider" aria-label="Visible range" tabindex="0"><div class="h l"></div><div class="h r"></div></div>`;
  const win = br.querySelector('.win');
  const sync = () => {
    const cw = sc.scrollWidth - TL_LABW || 1;
    win.style.left = `${(sc.scrollLeft / cw) * bw}px`;
    win.style.width = `${Math.min(bw, ((sc.clientWidth - TL_LABW) / cw) * bw)}px`;
    TL.left = sc.scrollLeft;
    TL.top = sc.scrollTop;
  };
  sc.onscroll = sync;
  sync();
  const zoomTo = (zoom, from) => {
    TL.zoom = clamp(zoom, 1, TL_ZOOM_MAX);
    tlCanvas(root, false);
    root.querySelector('#tscroll').scrollLeft = from;
  };
  sc.onwheel = (e) => {
    if (!e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    const cx = e.clientX - sc.getBoundingClientRect().left;
    const at = T0 + (sc.scrollLeft + cx - TL_LABW) / (((sc.clientWidth - TL_LABW) * TL.zoom) / (T1 - T0));
    const zoom = clamp(TL.zoom * (e.deltaY < 0 ? 1.25 : 0.8), 1, TL_ZOOM_MAX);
    zoomTo(zoom, TL_LABW + (at - T0) * (((sc.clientWidth - TL_LABW) * zoom) / (T1 - T0)) - cx);
  };
  win.onpointerdown = (e) => {
    e.preventDefault();
    e.stopPropagation();
    const mode = e.target.classList.contains('l') ? 'l' : e.target.classList.contains('r') ? 'r' : 'm';
    const [x0, l0, w0] = [e.clientX, win.offsetLeft, win.offsetWidth];
    win.setPointerCapture?.(e.pointerId);
    win.onpointermove = (ev) => {
      const dx = ev.clientX - x0;
      if (mode === 'm') {
        sc.scrollLeft = (clamp(l0 + dx, 0, bw - w0) / bw) * (sc.scrollWidth - TL_LABW);
        return;
      }
      let [l, w] = [l0, w0];
      if (mode === 'l') {
        l = clamp(l0 + dx, 0, l0 + w0 - 12);
        w = w0 + l0 - l;
      } else w = clamp(w0 + dx, 12, bw - l0);
      win.style.left = `${l}px`;
      win.style.width = `${w}px`;
      win.dataset.l = l;
      win.dataset.w = w;
    };
    win.onpointerup = () => {
      win.onpointermove = null;
      if (mode === 'm' || !win.dataset.w) return;
      const l = +win.dataset.l;
      zoomTo(bw / +win.dataset.w, 0);
      const s = root.querySelector('#tscroll');
      s.scrollLeft = (l / bw) * (s.scrollWidth - TL_LABW);
    };
  };
  br.querySelector('.mini').onpointerdown = (e) => {
    sc.scrollLeft = ((e.clientX - br.getBoundingClientRect().left) / bw) * (sc.scrollWidth - TL_LABW) - (sc.clientWidth - TL_LABW) / 2;
  };
}

function tlPaint(root) {
  const E = store.estate;
  tlAsk();
  const w = winResolve(TL.win, store.now());
  const F = figures({ from: w.from, to: w.to }, tlFilters(), E);
  root.querySelector('[data-act="win"]').innerHTML = `${I(w.icon, 's14')}<span>${esc(w.label)}</span>${I('chevron-down', 's14')}`;
  root.querySelector('[data-act="filter"]').classList.toggle('on', Object.values(TL.f).some(Boolean));
  const row = document.createElement('div');
  row.className = 'mapchips';
  row.innerHTML = tlChips(E);
  root.querySelector('.mapchips').replaceWith(row);
  fitChips(row);
  const left = root.querySelector('#tleft');
  left.innerHTML = tlLeft(E, F);
  left.querySelector('.lb').scrollTop = TL.listTop;
  tlCanvas(root, true);
}

function renderTimeline(root) {
  const zoom = [['out', 'zoom-out', 'Zoom out'], ['in', 'zoom-in', 'Zoom in'], ['fit', 'maximize-2', 'Fit']]
    .map(([k, ic, name]) => `<button class="iconbtn bd" data-act="zoom" data-k="${k}" aria-label="${name}">${I(ic)}</button>`).join('');
  root.innerHTML = `<div id="tl"><div class="page" style="padding-bottom:0"><div class="toolbar"><button class="btn" data-act="win" aria-haspopup="dialog" aria-expanded="false"></button>
    <button class="iconbtn bd" data-act="filter" aria-label="Filter" aria-haspopup="dialog" aria-expanded="false">${I('funnel')}</button><div class="mapchips"></div>${zoom}</div></div>
    <div id="tlbody"><div id="tleft"></div><div id="tcan"><div id="tscroll"></div><div id="tbrush"></div></div></div></div>`;
  // A redraw replaces the button an open popover hangs from.
  if (POP.el && !document.body.contains(POP.trigger)) {
    const next = root.querySelector(`[data-act="${POP.trigger.getAttribute('data-act')}"]`);
    if (next) {
      POP.trigger = next;
      next.setAttribute('aria-expanded', 'true');
    }
  }
  const act = (e) => {
    if (e.type === 'keydown' && e.key !== 'Enter') return;
    const el = e.target.closest('[data-act]');
    if (!el) return;
    if (e.type === 'keydown') e.preventDefault();
    const [what, id, k] = [el.getAttribute('data-act'), el.getAttribute('data-id'), el.getAttribute('data-k')];
    if (what === 'open') go({ item: id });
    else if (what === 'unset') {
      delete TL.f[k];
      tlPaint(root);
    } else if (what === 'zoom') {
      const sc = root.querySelector('#tscroll');
      const centre = (sc.scrollLeft + sc.clientWidth / 2) / sc.scrollWidth;
      TL.zoom = k === 'fit' ? 1 : clamp(TL.zoom * (k === 'in' ? 2 : 0.5), 1, TL_ZOOM_MAX);
      tlCanvas(root, false);
      sc.scrollLeft = centre * sc.scrollWidth - sc.clientWidth / 2;
      TL.left = sc.scrollLeft;
    } else if (what === 'win') {
      const reset = () => {
        TL.zoom = 1;
        TL.left = null;
        TL.listTop = 0;
        tlPaint(root);
      };
      openWindowPicker(el, {
        current: TL.win.p,
        text: TL.win.p === 'custom' ? TL.win.text : winResolve(TL.win, store.now()).label,
        now: store.now(),
        onPreset: (p) => {
          TL.win = { p };
          reset();
        },
        onApply: (win) => {
          TL.win = { p: 'custom', ...win };
          reset();
        },
      });
    } else if (what === 'filter') {
      openFilter(el, {
        groups: tlGroups(store.estate),
        on: TL.f,
        onToggle: (key, checked) => {
          TL.f[key] = checked;
          tlPaint(root);
        },
        onClear: () => {
          TL.f = {};
          tlPaint(root);
        },
      });
    }
  };
  ['click', 'keydown'].forEach((type) => root.querySelector('#tl').addEventListener(type, act));
  root.querySelector('#tleft').addEventListener('scroll', (e) => {
    if (e.target.classList?.contains('lb')) TL.listTop = e.target.scrollTop;
  }, true);
  tlPaint(root);
}

// Chips cut by `+N` live in a popover outside the page, so their remove buttons answer here.
document.addEventListener('click', (e) => {
  const b = e.target.closest?.('.chiplist [data-act="unset"]');
  if (b && route.view === 'timeline') {
    delete TL.f[b.getAttribute('data-k')];
    draw();
  }
});

const TL_CSS = `
#tl{display:flex;flex-direction:column;height:100%}
#tlbody{flex:1;min-height:0;display:flex;gap:16px;padding:0 32px 16px}
#tleft{width:460px;flex:none;display:flex;flex-direction:column;min-height:0;padding:16px;background:var(--bg);border:1px solid var(--border);border-radius:12px}
#tleft .tiles3{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:16px}
#tleft .tile{grid-column:auto}
#tleft .lh{display:flex;align-items:center;gap:8px;height:32px;font-weight:500;flex:none}
#tleft .lh .n{font:500 12px JBM,monospace;color:var(--sec)}
#tleft .lb{overflow:auto;flex:1}
#tl .empty{padding:48px 0;text-align:center;color:var(--sec);display:flex;flex-direction:column;align-items:center;gap:12px}
.tile{height:112px;border:1px solid var(--border);border-radius:8px;padding:14px 16px;display:flex;flex-direction:column;gap:6px;min-width:0}
.tile .tl{color:var(--sec);font-weight:500;display:flex;align-items:center;gap:6px;font-size:12px}
.tile .tv{font:500 22px/1.1 JBM,monospace;letter-spacing:-.02em;white-space:nowrap}
.tile .tg{margin-top:auto;height:14px;display:flex;align-items:flex-end;gap:2px;min-width:0}
.stack{display:flex;height:12px;gap:2px;min-width:0}
.stack i{height:100%;display:block;min-width:2px}
.stack i:last-child{border-radius:0 4px 4px 0}
#tcan{flex:1;min-width:0;display:flex;flex-direction:column;background:var(--bg);border:1px solid var(--border);border-radius:12px;overflow:hidden}
#tscroll{flex:1;overflow:auto;position:relative}
.tlsheet{position:relative;min-height:100%}
#tbrush{height:56px;flex:none;border-top:1px solid var(--border);position:relative;background:var(--alt)}
#tbrush .mini{position:absolute;left:0;right:0;top:4px;height:30px;cursor:pointer}
#tbrush .mini i{position:absolute;opacity:.75}
#tbrush .win{position:absolute;top:2px;height:34px;border:1.5px solid var(--blue);background:rgba(30,91,214,.08);border-radius:4px;cursor:grab}
#tbrush .win .h{position:absolute;top:0;bottom:0;width:8px;cursor:ew-resize}
#tbrush .win .h.l{left:-4px}#tbrush .win .h.r{right:-4px}
#tbrush .bx{position:absolute;bottom:3px;font:10px JBM,monospace;color:var(--sec);transform:translateX(-50%);white-space:nowrap}
.lane{position:absolute;left:0;height:${TL_ROW}px;border-bottom:1px solid var(--rule)}
.lane .ll{position:sticky;left:0;width:${TL_LABW}px;height:${TL_ROW - 1}px;display:flex;align-items:center;background:#fff;z-index:2;border-right:1px solid var(--rule);font:12px JBM,monospace;padding-right:8px}
.lane.grp .ll{font-weight:500}
.lane.step .ll{gap:6px;color:var(--sec)}
.lane.step.sel .ll{color:var(--text)}
.lane.sel .ll{background:var(--sel)}
.sp{position:absolute;top:7px;height:14px;border-radius:3px;cursor:pointer;min-width:3px;padding:0;overflow:hidden}
.sp .band{position:absolute;bottom:0;height:6px;box-shadow:0 -1px 0 #fff}
.sp.run{background-image:repeating-linear-gradient(135deg,rgba(255,255,255,.25) 0 4px,transparent 4px 8px)}
.sp.agg{top:12px;height:4px;background:#C9D6F2;cursor:default}
.sp.sel{box-shadow:0 0 0 2px #fff,0 0 0 3.5px var(--text)}
.wmark{position:absolute;top:0;bottom:0;border-left:1px dashed #C9CED4;pointer-events:none}
.nowline{position:absolute;top:0;bottom:0;border-left:2px solid var(--blue);pointer-events:none;z-index:1}
.selline{position:absolute;top:0;bottom:0;border-left:1px solid var(--text);pointer-events:none;z-index:1}
.taxis{position:sticky;top:0;height:${TL_HEAD}px;background:#fff;z-index:3;border-bottom:1px solid var(--border)}
.taxis span{position:absolute;font:11px JBM,monospace;color:var(--sec);display:inline-flex;align-items:center;gap:2px;white-space:nowrap}
`;
if (document.head) {
  const style = document.createElement('style');
  style.id = 'timeline-css';
  style.textContent = TL_CSS;
  document.head.appendChild(style);
}

if (!window.STATIC_DATA) setInterval(() => { if (route.view === 'timeline' && (TL.win.p !== 'custom' || TL.win.live)) draw(); }, 60000);
