// The Now view: the stage board with Waiting on you, and Ahead below it.
// Scroll offsets and Ahead's size live here because a redraw replaces every node.
const NW = { left: 0, tops: {}, aheadH: null, aheadCol: false, rowOpen: {}, shifted: null, pushed: 0 };
const NW_COLS = [['waiting', 'Waiting on you'], ['implement', 'Implement'], ['review', 'Review'], ['fix', 'Fix'], ['merge', 'Merge'], ['done', 'Done']];
const NW_NEAR_WAVES = 6;
const NW_DONE_MS = 86400000;
const NW_GAP = 8;
const NW_ROW_GAP = 6;
const NW_PANEL_DEFAULT = 640;
const NW_CLEAR_GAP = 16;
const NW_PUSH_GAP = 12;

function nwStateOf(t, E) {
  return t.kind === 'task' ? taskState(t, E) : ownState(t, E) || (nodeState(t, E) === 'done' ? 'done' : '');
}

// The "Waiting on you" column and the tab icon's dot read this one set.
function waitingItems(E = store.estate) {
  const open = E.decisions.filter((d) => d.state === 'open');
  const folded = new Set();
  const nodes = [];
  for (const t of Object.values(E.nodes)) {
    const s = nwStateOf(t, E);
    if (s !== 'held' && s !== 'failed') continue;
    const ans = s === 'failed' ? open.find((d) => d.subject === t.id && d.holds.includes(t.id)) : undefined;
    if (ans) folded.add(ans.id);
    nodes.push({ t, st: s, ans });
  }
  return [...open.filter((d) => !folded.has(d.id)).map((d) => ({ dec: d })), ...nodes];
}

function nwBoard(E) {
  const now = store.now();
  const c = { waiting: waitingItems(E), implement: [], review: [], fix: [], merge: [], done: [] };
  for (const t of Object.values(E.nodes)) {
    const s = nwStateOf(t, E);
    if (s === 'held' || s === 'failed') continue;
    if (s === 'implement' || s === 'review' || s === 'fix') c[s].push({ t, st: s });
    else if (s.endsWith('investigate')) c.fix.push({ t, st: s });
    else if (s.startsWith('queued-')) c[s.slice(7)]?.push({ t, st: s });
    else if (s === 'merge' || s === 'wait-merge') c.merge.push({ t, st: s });
    else if (s === 'done') {
      if (t.parent && isDone(E.nodes[t.parent])) continue;
      const m = runsOf(t.id, E).filter((r) => r.step === 'merge' && r.e).pop();
      if (m && now - m.e < NW_DONE_MS) c.done.push({ t, st: s, at: m.e });
    }
  }
  c.done.sort((a, b) => b.at - a.at);
  return c;
}

function nwCard(x, col, E, now) {
  const act = (id) => `data-now="open" data-id="${esc(id)}"`;
  if (x.dec) {
    const d = x.dec;
    return `<div class="card${route.item === d.id ? ' sel' : ''}" ${act(d.id)} tabindex="0">
      <div class="l1">${SI('waiting')}<span class="id mono trunc">${esc(d.slug)}</span><span class="mono sec">${pnDur(now - Date.parse(d.raised))}</span></div>
      <div class="t">${pnInl(d.question)}</div><div class="l3"><span class="mono sec">holds ${d.holds.length}</span><span class="grow"></span><button class="btn sm needs" ${act(d.id)}>Answer</button></div></div>`;
  }
  const t = x.t;
  const rs = runsOf(t.id, E);
  const live = rs.filter((r) => r.e === null).pop();
  const last = rs[rs.length - 1];
  let time = '';
  let l3 = '';
  if (x.st === 'held') {
    time = pnDur(now - live.s);
    l3 = `<span class="mono sec">lease silent</span><span class="grow"></span><button class="btn sm heldb" data-now="takeback" data-id="${esc(t.id)}">Take back</button>`;
  } else if (x.st === 'failed') {
    time = last ? pnDur(now - (last.e ?? last.s)) : '';
    l3 = `<span class="mono sec">merge failed</span>${x.ans ? `<span class="grow"></span><button class="btn sm needs" ${act(x.ans.id)}>Answer</button>` : ''}`;
  } else if (x.st === 'done') {
    time = pnT(x.at);
    l3 = `<span class="mono sec trunc">${esc(specOf(t.id, E))}</span>`;
  } else if (x.st === 'wait-merge' || x.st.startsWith('queued-')) {
    time = last?.e ? pnDur(now - last.e) : '';
    l3 = '<span class="mono sec">queued</span>';
  } else if (x.st === 'merge') {
    time = pnDur(now - live.s);
    l3 = `${runChip(live)}<span class="mono sec">merging</span>`;
  } else {
    time = pnDur(now - live.s);
    const n = rs.filter((r) => r.step === x.st).length;
    l3 = `${runChip(live)}${n > 1 ? `<span class="rounds">×${n}</span>` : ''}`;
  }
  return `<div class="card${route.item === t.id ? ' sel' : ''}" ${act(t.id)} tabindex="0">
    <div class="l1">${col === 'waiting' ? SI(x.st) : ''}<span class="id mono trunc" data-tip="${esc(t.id)}">${esc(t.id)}</span>${t.kind === 'task' ? '' : `<span class="mono sec kind">${t.kind}</span>`}<span class="mono sec">${time}</span></div>
    <div class="t">${esc(t.title)}</div><div class="l3">${l3}</div></div>`;
}

function nwAhead(E) {
  const pend = Object.values(E.nodes).filter((t) => !EXITED.includes(t.status) && (t.kind === 'task' ? ['ready', 'blocked', 'waiting', 'stuck'].includes(taskState(t, E)) : !ownState(t, E) && t.sched.some((x) => x[2] === 'planned')));
  const by = {};
  const stuck = pend.filter((t) => t.kind === 'task' && stuckSched(t));
  for (const t of pend.filter((t) => !stuck.includes(t))) {
    const w = (t.sched.find((x) => x[2] === 'planned') || [E.meta.wave])[0];
    (by[w] ||= []).push(t);
  }
  const ws = Object.keys(by).map(Number).sort((a, b) => a - b);
  const rows = ws.slice(0, NW_NEAR_WAVES).map((w) => ({ lab: waveLabel([w]), key: `w${w}`, items: by[w].map((t) => ({ t })) }));
  const far = ws.slice(NW_NEAR_WAVES);
  if (far.length) {
    const g = {};
    far.forEach((w) => by[w].forEach((t) => (g[t.parent || t.id] ||= []).push(t)));
    rows.push({ lab: waveLabel([far[0], far.at(-1)]), key: 'far', items: Object.entries(g).map(([p, ts]) => ({ c: E.nodes[p], n: ts.length })) });
  }
  if (stuck.length) rows.push({ lab: SI('stuck', 's14', 'No wave'), key: 'stuck', items: stuck.map((t) => ({ t })) });
  return { rows, count: pend.length };
}

function nwChip(x, E) {
  const n = x.t || x.c;
  const cls = route.item === n.id ? ' sel' : x.t && nodeState(x.t, E) === 'ready' ? ' rdy' : '';
  return `<button class="chip${cls}" data-now="open" data-id="${esc(n.id)}" data-tip="${esc(n.title)}">${SI(nodeState(n, E), 's14')}<span>${esc(n.id)}</span>${x.c ? `<span class="sec">${x.n}</span>` : ''}</button>`;
}

function nwAheadHeight() {
  return NW.aheadCol ? 40 : NW.aheadH ?? Math.round((window.innerHeight - 48) * 0.36);
}

function nwPanelWidth() {
  const w = typeof getComputedStyle === 'function' ? parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--pw')) : NaN;
  return Math.min(w || NW_PANEL_DEFAULT, window.innerWidth);
}

// The fade over a column counts the cards whose bottom edge is below the fold; each height carries
// the gap under it, so the viewport grows by the same gap and a card is counted exactly when its
// own bottom is out of view.
function nwFade(col) {
  const body = col.querySelector('.colbody');
  const fade = col.querySelector('.colfade');
  const hidden = hiddenCount([...body.children].map((c) => c.offsetHeight + NW_GAP), { scrollTop: body.scrollTop, height: body.clientHeight + NW_GAP });
  fade.classList.toggle('off', !hidden);
  fade.firstChild.textContent = `+${hidden}`;
}

function nwFitRow(row) {
  const chips = [...row.children];
  const more = document.createElement('button');
  more.className = 'chip more';
  more.textContent = `+${chips.length}`;
  row.appendChild(more);
  const fit = cutAt(chips.map((c) => c.getBoundingClientRect().width), row.getBoundingClientRect().width, more.getBoundingClientRect().width, NW_ROW_GAP);
  if (fit >= chips.length) {
    more.remove();
    return;
  }
  chips.slice(fit).forEach((c) => c.remove());
  more.textContent = `+${chips.length - fit}`;
  more.setAttribute('data-now', 'rowopen');
  more.setAttribute('data-k', row.dataset.row);
}

function nwSplit(root) {
  const split = root.querySelector('#split');
  const ahead = root.querySelector('#ahead');
  const now = root.querySelector('#now');
  const settle = (h) => {
    NW.aheadCol = h < 64;
    if (!NW.aheadCol) NW.aheadH = h;
    go();
  };
  split.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    split.classList.add('drag');
    const box = now.getBoundingClientRect();
    const move = (ev) => {
      ahead.style.height = `${Math.max(40, Math.min(box.height - 160, box.bottom - ev.clientY - 4))}px`;
    };
    const up = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
      split.classList.remove('drag');
      settle(parseFloat(ahead.style.height));
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  });
  split.addEventListener('keydown', (e) => {
    const step = e.key === 'ArrowUp' ? 24 : e.key === 'ArrowDown' ? -24 : 0;
    if (!step) return;
    e.preventDefault();
    settle(Math.max(40, Math.min(now.getBoundingClientRect().height - 160, nwAheadHeight() + step)));
  });
}

function renderNow(root) {
  const E = store.estate;
  const now = store.now();
  const c = nwBoard(E);
  const ah = nwAhead(E);
  const cols = NW_COLS.map(([k, label]) => `<section class="col" data-col="${k}">
    <div class="colhead${k === 'waiting' ? ' needs' : ''}">${SI(k, '', '')}<span>${label}</span>${c[k].length ? `<span class="n">${c[k].length}</span>` : ''}<span class="grow"></span>${k === 'waiting'
      ? `<button class="iconbtn${store.notify ? ' on' : ''}" data-now="notify" aria-label="Browser notifications" aria-pressed="${store.notify}" data-tip="${store.notify ? 'notifications on' : 'notify me'}">${I(store.notify ? 'bell-ring' : 'bell')}</button>` : ''}</div>
    <div class="colbody">${c[k].map((x) => nwCard(x, k, E, now)).join('')}</div><div class="colfade off" aria-hidden="true"><span class="chip more"></span></div></section>`).join('');
  const rows = ah.rows.map((r) => `<div class="wrow"><span class="wl">${r.lab}</span><div class="chips${NW.rowOpen[r.key] ? ' open' : ''}" data-row="${r.key}">${r.items.map((x) => nwChip(x, E)).join('')}</div></div>`).join('');
  root.innerHTML = `<div id="now"${route.item ? ' class="pushed"' : ''}><div id="board">${route.item ? '<div class="push"></div>' : ''}<div id="cols">${cols}</div></div>
    <div id="split" role="separator" aria-orientation="horizontal" aria-label="Resize Ahead" tabindex="0"><span class="grip">${I('grip-horizontal', 's12')}</span></div>
    <section id="ahead" aria-label="Ahead" style="height:${nwAheadHeight()}px"><div class="hd">${I('lock')}<span>Ahead</span>${ah.count ? `<span class="n">${ah.count}</span>` : ''}<span class="grow"></span>
      <button class="iconbtn" data-now="aheadcol" aria-label="${NW.aheadCol ? 'Expand' : 'Collapse'} Ahead" aria-expanded="${!NW.aheadCol}">${I(NW.aheadCol ? 'chevron-up' : 'chevron-down')}</button></div>
      <div class="bd">${rows}</div></section></div>`;

  const board = root.querySelector('#board');
  root.querySelectorAll('.col').forEach((col) => {
    const body = col.querySelector('.colbody');
    body.scrollTop = NW.tops[col.dataset.col] || 0;
    body.addEventListener('scroll', () => nwFade(col));
    nwFade(col);
  });
  root.querySelectorAll('.wrow .chips:not(.open)').forEach(nwFitRow);
  nwSplit(root);

  // The spacer leads the columns while the panel is open, so the scroll moves by its width and the columns keep their place.
  const pushed = route.item ? nwPanelWidth() + NW_PUSH_GAP : 0;
  NW.left = Math.max(0, NW.left + pushed - NW.pushed);
  NW.pushed = pushed;
  board.scrollLeft = NW.left;
  if (route.item === NW.shifted) return;
  NW.shifted = route.item || null;
  const card = route.item && [...board.querySelectorAll('.card')].find((x) => x.dataset.id === route.item);
  if (!card) return;
  const body = card.closest('.colbody');
  const br = body.getBoundingClientRect();
  const cr = card.getBoundingClientRect();
  if (cr.bottom > br.bottom) body.scrollTop += cr.bottom - br.bottom;
  else if (cr.top < br.top) body.scrollTop -= br.top - cr.top;
  NW.tops[body.closest('.col').dataset.col] = body.scrollTop;
  const clear = nwPanelWidth() + NW_CLEAR_GAP - card.closest('.col').getBoundingClientRect().left;
  if (clear > 0) board.scrollLeft = Math.max(0, board.scrollLeft - clear);
  // The scroll event is async and a second redraw can come before it: record the offset now.
  NW.left = board.scrollLeft;
}

// The spacer follows --pw by CSS alone, so a resize moves the scroll by the same delta and keeps NW.pushed in step for the next redraw.
window.addEventListener('panelwidth', () => {
  const board = document.getElementById('board');
  if (!board || !document.getElementById('now')?.classList.contains('pushed')) return;
  const pushed = nwPanelWidth() + NW_PUSH_GAP;
  board.scrollLeft = Math.max(0, board.scrollLeft + pushed - NW.pushed);
  NW.left = board.scrollLeft;
  NW.pushed = pushed;
});

// Scroll does not bubble; the capture listener keeps the offsets a redraw would reset.
document.addEventListener(
  'scroll',
  (e) => {
    const el = e.target;
    if (!el?.matches) return;
    if (el.matches('#board')) NW.left = el.scrollLeft;
    else if (el.matches('.colbody')) NW.tops[el.closest('.col').dataset.col] = el.scrollTop;
  },
  true,
);

window.addEventListener('resize', () => document.querySelectorAll('#main .col').forEach(nwFade));

function nwAct(el) {
  const { now: act, id, k } = el.dataset;
  if (act === 'open') go({ item: id, tab: null });
  else if (act === 'takeback') store.takeBack(id);
  else if (act === 'notify') store.setNotify(!store.notify).then(() => go());
  else if (act === 'aheadcol') {
    NW.aheadCol = !NW.aheadCol;
    go();
  } else if (act === 'rowopen') {
    NW.rowOpen[k] = true;
    go();
  }
}

document.addEventListener('click', (e) => {
  const el = e.target.closest?.('#main [data-now]');
  if (!el) return;
  e.preventDefault();
  nwAct(el);
});

document.addEventListener('keydown', (e) => {
  const el = e.target.closest?.('#main .card[data-now]');
  if (!el || e.target !== el || e.key !== 'Enter') return;
  e.preventDefault();
  nwAct(el);
});

const NW_CSS = `
#now{display:flex;flex-direction:column;height:100%}
#board{flex:1;min-height:120px;display:flex;padding:16px 32px 12px;overflow-x:auto}
#cols{display:flex;gap:12px;flex:none;width:calc(100cqw - 64px);min-width:1092px}
#board .push{flex:none;width:var(--pw);margin-right:12px}
#now.pushed #ahead .hd,#now.pushed #ahead .bd{padding-left:calc(var(--pw) + 44px)}
.col{position:relative;flex:1 1 0;min-width:160px;display:flex;flex-direction:column;min-height:0;gap:8px}
.col[data-col=waiting]{flex-grow:1.4;min-width:220px;margin-right:12px}
.col[data-col=waiting]::after{content:"";position:absolute;top:0;bottom:0;right:-12px;width:1px;background:var(--border)}
.colhead{display:flex;align-items:center;gap:8px;height:36px;padding:0 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg);font-weight:500;flex:none}
.colhead .n{font:500 12px JBM,monospace;color:var(--sec)}
.colhead.needs{background:var(--needs-bg);border-color:var(--needs-bd);color:var(--needs)}
.colhead.needs .n{color:var(--needs)}
.colhead .grow,.card .l3 .grow,#ahead .hd .grow{flex:1}
.colbody{flex:1;min-height:0;overflow-y:auto;scrollbar-width:none;display:flex;flex-direction:column;gap:8px}
.colbody::-webkit-scrollbar{display:none}
.colfade{position:absolute;left:0;right:0;bottom:0;height:64px;background:linear-gradient(rgba(241,243,245,0),var(--canvas) 70%);display:flex;align-items:flex-end;justify-content:center;padding-bottom:4px;pointer-events:none;transition:opacity .15s}
.colfade.off{opacity:0}
.card{min-width:0;overflow:hidden;border:1px solid var(--border);border-radius:8px;padding:10px 12px;background:var(--bg);display:flex;flex-direction:column;gap:4px;cursor:pointer;flex:none;height:118px}
.card:hover{border-color:var(--grey)}
.card.sel,.chip.sel{border-color:var(--blue);background:var(--sel)}
.card .l1{display:flex;align-items:center;gap:8px}
.card .l1 .id{flex:1}
.card .t{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;height:38px}
.card .l3{display:flex;align-items:center;gap:6px;margin-top:auto;min-width:0}
.btn.needs{background:var(--needs);border-color:var(--needs);color:var(--bg)}
#split{flex:none;height:9px;cursor:row-resize;position:relative;display:grid;place-items:center}
#split::before{content:"";position:absolute;left:0;right:0;top:4px;height:1px;background:var(--border)}
#split .grip{position:relative;opacity:0;color:var(--sec);background:var(--bg);border:1px solid var(--border);border-radius:4px;height:14px;width:28px;display:grid;place-items:center}
#split:hover .grip,#split.drag .grip,#split:focus-visible .grip{opacity:1}
#split:hover::before,#split.drag::before{background:var(--blue)}
#ahead{flex:none;display:flex;flex-direction:column;min-height:40px;overflow:hidden;background:var(--bg);border-top:1px solid var(--border)}
#ahead .hd{display:flex;align-items:center;gap:8px;height:40px;padding:0 24px 0 32px;flex:none;font-weight:500}
#ahead .hd .n{font:500 12px JBM,monospace;color:var(--sec)}
#ahead .bd{overflow:auto;padding:0 32px 16px}
.wrow{display:flex;align-items:center;gap:12px;min-height:38px;border-top:1px solid var(--rule);padding:6px 0}
.wrow .wl{width:64px;flex:none}
.wrow .chips{flex:1;display:flex;gap:6px;overflow:hidden;min-width:0;align-items:center}
.wrow .chips.open{flex-wrap:wrap}
`;

if (document.head) {
  const style = document.createElement('style');
  style.id = 'now-css';
  style.textContent = NW_CSS;
  document.head.appendChild(style);
}
