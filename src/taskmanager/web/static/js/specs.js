// `open` maps a spec or plan to whether its children show; `f` maps a filter key (`st:`, `sp:`
// plus a value) to true. Both outlive a redraw.
const SP = { open: {}, f: {} };

const spOn = (pre) => Object.keys(SP.f).filter((k) => SP.f[k] && k.startsWith(pre)).map((k) => k.slice(pre.length));

const spKids = (n, E) => n.children.filter((c) => E.nodes[c]);

function spGroups(E) {
  return [
    ['State', MAP_STATES.map(([k, l]) => [`st:${k}`, l, k === 'running' ? 'implement' : k])],
    ['Spec', E.meta.specs.map((s) => [`sp:${s}`, s])],
  ].filter(([, opts]) => opts.length);
}

function spOpen(E) {
  E.meta.specs.forEach((s) => {
    if (!(s in SP.open)) SP.open[s] = !specFinished(E.nodes[s]);
  });
  return SP.open;
}

function spAttention(a) {
  const one = (n, cls, tip, icon) => (n ? `<span class="${cls}" data-tip="${tip}">${I(icon, 's14')}${n}</span>` : '');
  return one(a.waiting, 'st-waiting', 'decisions waiting', 'circle-help') + one(a.held, 'st-held', 'held', 'hourglass')
    + one(a.findings, 'st-findings', 'open findings', 'flag') + one(a.failed, 'st-failed', 'failed verifications', 'octagon-x');
}

function spRow(n, depth, ctx, open, E) {
  const st = nodeState(n, E);
  const container = n.kind !== 'task';
  const [done, total] = progress(n, E);
  const chev = container
    ? `<button class="iconbtn" data-act="tog" data-id="${esc(n.id)}" aria-label="${open ? 'Collapse' : 'Expand'}" aria-expanded="${open}">${I(open ? 'chevron-down' : 'chevron-right', 's14')}</button>`
    : '';
  const prog = container ? (total ? `${pnSegbar(done / total)}<span class="mono sec">${done}/${total}</span>` : '') : stateChip(st);
  return `<div class="trow k-${n.kind}${route.item === n.id ? ' sel' : ''}" style="--ind:${depth * 20 + 36}px" data-act="open" data-id="${esc(n.id)}" tabindex="0">
    <span class="chev">${chev}</span>${container ? SI(st) : '<span></span>'}
    <span class="nm"><span class="mono trunc" data-tip="${esc(n.id)}">${esc(rel(n.id, ctx))}</span><span class="sec trunc">${esc(n.title)}</span></span>
    <span class="att">${spAttention(attention(n, E))}</span><span class="prog">${prog}</span><span class="span">${pnWspan(span(n, E))}</span></div>`;
}

function spRows(E) {
  const [fst, fsp] = [spOn('st:'), spOn('sp:')];
  const open = spOpen(E);
  const own = (n) => fst.includes(mapBucket(nodeState(n, E)));
  const holds = (n) => own(n) || mdlDescendants(n.id, E).some((d) => own(E.nodes[d]));
  let rows = [];
  const walk = (id, depth, ctx) => {
    const n = E.nodes[id];
    if (n.kind === 'task') {
      if (!fst.length || own(n)) rows.push(spRow(n, depth, ctx, false, E));
      return;
    }
    if (fst.length && !holds(n)) return;
    const shown = fst.length || open[id];
    rows.push(spRow(n, depth, ctx, shown, E));
    if (shown) spKids(n, E).forEach((c) => walk(c, depth + 1, id));
  };
  const specs = E.meta.specs.filter((s) => !fsp.length || fsp.includes(s));
  const live = (s) => !specFinished(E.nodes[s]);
  const cards = [];
  [...specs.filter(live), ...specs.filter((s) => !live(s))].forEach((s) => {
    rows = [];
    walk(s, 0, null);
    if (rows.length) cards.push(`<div class="spcard">${rows.join('')}</div>`);
  });
  return cards;
}

function spChips(E) {
  const labels = {};
  spGroups(E).forEach(([g, opts]) => opts.forEach(([k, l]) => (labels[k] = [g, l])));
  return Object.keys(SP.f).filter((k) => SP.f[k] && labels[k]).map((k) => `<span class="chip filt"><span class="sec">${esc(labels[k][0])}</span><span>${esc(labels[k][1])}</span><button data-act="unset" data-k="${esc(k)}" aria-label="Remove filter">${I('x', 's12')}</button></span>`).join('');
}

function renderSpecs(root) {
  const E = store.estate;
  const rows = spRows(E);
  const any = Object.values(SP.open).some(Boolean);
  const label = any ? 'Collapse all' : 'Expand all';
  const filtered = Object.values(SP.f).some(Boolean);
  root.innerHTML = `<div class="page"><div class="toolbar"><button class="iconbtn bd" data-act="treeall" aria-label="${label}" data-tip="${label}">${I(any ? 'chevrons-down-up' : 'chevrons-up-down')}</button>
    <button class="iconbtn bd${filtered ? ' on' : ''}" data-act="filter" aria-label="Filter" aria-haspopup="dialog" aria-expanded="false">${I('funnel')}</button><div class="spchips">${spChips(E)}</div></div>
    <div class="sprows">${rows.join('') || `<div class="empty">${I('funnel', 's20')}<span>Nothing matches these filters</span><button class="btn" data-act="clear">Clear filters</button></div>`}</div></div>`;
  const chips = root.querySelector('.spchips');
  if (chips.children.length) fitChips(chips);
  const page = root.querySelector('.page');
  page.addEventListener('click', spAct);
  page.addEventListener('keydown', spAct);
}

function spToggle(id) {
  SP.open[id] = !SP.open[id];
}

function spAct(e) {
  const keyed = e.type === 'keydown';
  if (keyed && e.key !== 'Enter' && e.key !== ' ') return;
  const el = e.target.closest('[data-act]');
  if (!el) return;
  const [what, id, k] = [el.getAttribute('data-act'), el.getAttribute('data-id'), el.getAttribute('data-k')];
  // A key press only acts on the control that has focus; Space on a row, or on the filter button, is the browser's.
  if (keyed && !(what === 'tog' || what === 'treeall' || (what === 'open' && e.key === 'Enter' && e.target === el))) return;
  if (keyed) e.preventDefault();
  if (what === 'open') return go({ item: id });
  if (what === 'filter') return spFilter(el);
  if (what === 'tog') spToggle(id);
  else if (what === 'treeall') {
    // The redraw replaces this button, so the document's click handler would pin its tip to a detached node.
    e.stopPropagation();
    closePop(false);
    hideTip();
    const open = !Object.values(SP.open).some(Boolean);
    Object.values(store.estate.nodes).filter((n) => n.kind !== 'task').forEach((n) => (SP.open[n.id] = open));
  } else if (what === 'unset') delete SP.f[k];
  else if (what === 'clear') SP.f = {};
  draw();
}

function spFilter(trigger) {
  const repoint = () => {
    // The redraw replaced the trigger the popover is anchored to.
    const next = document.querySelector('#main [data-act="filter"]');
    next.setAttribute('aria-expanded', 'true');
    POP.trigger = next;
  };
  openFilter(trigger, {
    groups: spGroups(store.estate),
    on: SP.f,
    onToggle(key, checked) {
      SP.f[key] = checked;
      draw();
      repoint();
    },
    onClear() {
      SP.f = {};
      draw();
    },
  });
}

// Chips cut by `+N` live in a popover outside the page, so their remove buttons answer here.
document.addEventListener('click', (e) => {
  const b = e.target.closest?.('.chiplist [data-act="unset"]');
  if (b && route.view === 'specs') {
    delete SP.f[b.getAttribute('data-k')];
    draw();
  }
});

const SP_CSS = `
.page{padding:20px 32px 32px}
.toolbar{display:flex;align-items:center;gap:8px;height:32px;margin-bottom:16px}
.iconbtn.bd{border:1px solid var(--border);width:32px;height:32px}
.iconbtn.on{background:var(--sel);color:var(--blue)}
.chip.filt{font-family:Geist,system-ui,sans-serif;background:var(--sel);border-color:#C5D5F5}
.chip.filt button{display:inline-grid;place-items:center;color:var(--sec)}
.spcard{background:var(--bg);border:1px solid var(--border);border-radius:8px;overflow:hidden;margin-bottom:12px}
.spcard .trow:last-child{border-bottom:0}
.sprows .empty{padding:48px 0;text-align:center;color:var(--sec);display:flex;flex-direction:column;align-items:center;gap:12px}
.spchips{flex:1;min-width:0;display:flex;gap:6px;align-items:center;overflow:hidden}
.trow{display:grid;grid-template-columns:var(--ind) 16px minmax(0,1fr) 120px 144px 88px;align-items:center;gap:10px;height:52px;border-bottom:1px solid var(--rule);padding-right:8px;cursor:pointer}
.trow.k-spec{background:#F4F6F8;border-bottom-color:var(--border)}
.trow.k-plan{background:var(--alt)}
.trow.k-spec .nm .mono{font-size:13px}
.trow:hover{background:var(--alt)}
.trow.sel{background:var(--sel)}
.trow .chev{display:flex;justify-content:flex-end;align-self:stretch}
.trow .chev .iconbtn{width:36px;height:100%;border-radius:0}
.trow .nm{display:flex;flex-direction:column;min-width:0;gap:2px}
.trow .nm .mono{font-weight:700;font-size:12.5px}
.trow .nm .sec{line-height:1.3;font-size:12px}
.trow .att{display:flex;gap:10px;justify-content:flex-end}
.trow .att span{display:inline-flex;align-items:center;gap:3px;font:500 12px JBM,monospace}
.trow .prog{display:flex;align-items:center;gap:8px;min-width:0}
.trow .span{display:flex}
.trow .segs i{width:4px;height:10px}
@container (max-width:1000px){.trow{grid-template-columns:var(--ind) 16px minmax(0,1fr) auto 48px 76px}.trow .segs{display:none}}
`;
if (document.head) {
  const style = document.createElement('style');
  style.id = 'specs-css';
  style.textContent = SP_CSS;
  document.head.appendChild(style);
}
