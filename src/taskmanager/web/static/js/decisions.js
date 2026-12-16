// The Decisions ledger, and the decision drawer of the item panel (`PANEL_ITEMS.decision`).
// A decision changes only when the store's ops arrive: a write that is refused leaves the form as typed.
const DC = {
  shut: {},
  filter: {},
  form: {},
  hl: null,
  hlTimer: null,
  after: null,
  busy: null,
  keep: null,
  queued: false,
};
const DC_WD = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const DC_STATES = [['open', 'waiting', 'Open'], ['answered', 'done', 'Answered'], ['withdrawn', 'withdrawn', 'Withdrawn']];
const DC_LABEL = { open: 'Open', answered: 'Answered', withdrawn: 'Withdrawn' };
const DC_HOLD_CHIPS = 4;
const DC_HL_MS = 1800;
const DC_DOING = { answered: 'answering', withdrawn: 'withdrawing', open: 'reopening' };

const dcAt = (d) => Date.parse(d.state === 'open' ? d.raised : d.at);

function dcDayLabel(t, now) {
  const k = mdlDay(t);
  const before = new Date(now);
  before.setDate(before.getDate() - 1);
  if (k === mdlDay(now)) return 'Today';
  if (k === mdlDay(before)) return 'Yesterday';
  const d = new Date(t);
  const year = d.getFullYear() === new Date(now).getFullYear() ? '' : `, ${d.getFullYear()}`;
  return `<span class="wd">${DC_WD[d.getDay()]}</span> ${PN_MON[d.getMonth()]} ${d.getDate()}${year}`;
}

const dcSpin = () => I('circle-dashed', 's14 dcspin');
const dcBusyOn = (d, act) => DC.busy?.id === d.id && (act === undefined || DC.busy.act === act);
// The write succeeded and the decision has not yet changed state in the store.
const dcPending = (d) => (DC.after?.id === d.id && DC.after.state !== d.state ? DC_DOING[DC.after.state] : null);
const dcPendMark = (d, cls) => {
  const doing = dcPending(d);
  return doing ? `<span class="pend ${cls}" role="img" aria-label="${doing}">${dcSpin()}</span>` : '';
};
// A button of the busy decision is disabled; the clicked one also says so and shows the spinner.
const dcBtn = (d, act, cls, label, icon = '') => {
  const on = dcBusyOn(d, act);
  return `<button class="btn${cls}" data-dc="${act}"${on ? ' aria-busy="true"' : ''}${dcBusyOn(d) ? ' disabled' : ''}>${on ? dcSpin() : icon}${label}</button>`;
};

const dcChosen = (d, a = d) => d.options.find((o) => o[0] === a.chosen)?.[1] ?? a.text;

function dcNodeChip(id, act) {
  const n = store.estate.nodes[id];
  return `<button class="chip" ${act} data-id="${esc(id)}" data-tip="${esc(n.title)}">${SI(nodeState(n), 's14', '')}<span>${esc(id)}</span></button>`;
}

function dcHoldChips(d, max, act) {
  const more = d.holds.length > max ? `<button class="chip more" ${act} data-id="${esc(d.id)}">+${d.holds.length - max}</button>` : '';
  return d.holds.slice(0, max).map((h) => dcNodeChip(h, act)).join('') + more;
}

const dcSpecChip = (d, act) => (d.spec ? dcNodeChip(d.spec, act) : '<span></span>');

function dcRow(d, now) {
  const when = d.state === 'open' ? pnDur(now - dcAt(d)) : pnT(dcAt(d));
  const second = d.state === 'open'
    ? `<span class="holds">${dcHoldChips(d, DC_HOLD_CHIPS, 'data-dc="open"')}</span>`
    : `<span class="ic">${I('arrow-right', 's14')}</span><span class="ans trunc">${d.state === 'withdrawn' ? esc(d.withdrawn_reason) : pnInl(dcChosen(d))}</span>`;
  const cls = `drow${route.item === d.id ? ' sel' : ''}${DC.hl === d.id ? ' hl' : ''}`;
  return `<div class="${cls}" data-dc="row" data-id="${esc(d.id)}" tabindex="0">${SI(pnDecIcon(d), '', DC_LABEL[d.state])}<div><div class="q2">${pnInl(d.question)}${dcPendMark(d, 'inrow')}</div><div class="l2">${second}</div></div>${dcSpecChip(d, 'data-dc="open"')}<span class="mono sec dtime">${when}</span></div>`;
}

const dcChev = (shut) => `<span class="chev">${I(shut ? 'chevron-right' : 'chevron-down')}</span>`;

function dcSection([state, icon, label], list, now) {
  if (!list.length) return '';
  const groups = [];
  for (const d of list) {
    const t = dcAt(d);
    const key = mdlDay(t);
    const last = groups.at(-1);
    if (last?.key === key) last.items.push(d);
    else groups.push({ key, t, items: [d] });
  }
  const shut = DC.shut[state];
  const cards = groups.map((g) => {
    const k = state + g.key;
    const closed = DC.shut[k];
    return `<div class="dcard"><div class="day" data-dc="col" data-k="${k}" tabindex="0" role="button" aria-expanded="${!closed}"><span class="lbl">${dcDayLabel(g.t, now)}</span><span class="cnt">${g.items.length}</span>${dcChev(closed)}</div>${closed ? '' : g.items.map((d) => dcRow(d, now)).join('')}</div>`;
  });
  return `<section class="ledger"><h2 class="lh" data-dc="col" data-k="${state}" tabindex="0" role="button" aria-expanded="${!shut}">${SI(icon, '', '')}<span class="lbl">${label}</span><span class="n">${list.length}</span>${dcChev(shut)}</h2>${shut ? '' : cards.join('')}</section>`;
}

const dcSpecKeys = () => Object.keys(DC.filter).filter((k) => DC.filter[k]);

function dcGroups() {
  const specs = [...new Set(store.estate.decisions.map((d) => d.spec || ''))].sort();
  return [['Spec', specs.map((s) => [`sp:${s}`, s || 'No spec'])]];
}

function dcToolbar() {
  const on = dcSpecKeys();
  const chips = on.map((k) => `<span class="chip filt"><span class="sec">Spec</span><span>${esc(k.slice(3) || 'No spec')}</span><button data-dc="unfilter" data-k="${esc(k)}" aria-label="Remove filter">${I('x', 's12')}</button></span>`).join('');
  return `<div class="dtool"><button class="iconbtn bd${on.length ? ' on' : ''}" data-dc="filter" aria-label="Filter" aria-haspopup="dialog" aria-expanded="false">${I('funnel')}</button>${chips}</div>`;
}

function renderDecisions(root) {
  const E = store.estate;
  const now = store.now();
  if (DC.after && route.item !== DC.after.id && dcFind(DC.after.id)?.state === DC.after.state) DC.after = null;
  const on = dcSpecKeys().map((k) => k.slice(3));
  const shown = E.decisions.filter((d) => !on.length || on.includes(d.spec || ''));
  const body = DC_STATES.map((s) => dcSection(s, shown.filter((d) => d.state === s[0]).sort((a, b) => dcAt(b) - dcAt(a)), now)).join('');
  const empty = on.length
    ? `<div class="dempty">${I('funnel', 's20')}<span>Nothing matches these filters</span><button class="btn" data-dc="clear">Clear filters</button></div>`
    : `<div class="dempty">${SI('done', 's20', '')}<span>No decisions</span></div>`;
  root.innerHTML = `<div class="dpage">${dcToolbar()}${body || empty}</div>`;
}

function dcForm(id) {
  return (DC.form[id] ??= { wd: false });
}

const dcRecommended = (d) => d.options.find((o) => o[3])?.[0];
const dcSelected = (d) => {
  const f = dcForm(d.id);
  return 'sel' in f ? f.sel : dcRecommended(d);
};
const dcCanAnswer = (d) => {
  const sel = dcSelected(d);
  return Boolean(sel) && (sel !== '__other' || Boolean((dcForm(d.id).text || '').trim()));
};

function dcOptions(d) {
  const open = d.state === 'open';
  const sel = open ? dcSelected(d) : null;
  const known = d.options.some((o) => o[0] === d.chosen);
  const rows = d.options.map(([key, label, desc, rec]) => {
    const cls = open ? (sel === key ? 'on' : '') : d.chosen === key ? 'chosen' : 'muted';
    const lead = open ? '<span class="radio"></span>' : d.chosen === key ? `<span class="ic st-done lead">${I('circle-check')}</span>` : '<span></span>';
    const attrs = open ? ` data-dc="opt" data-o="${esc(key)}" tabindex="0" role="radio" aria-checked="${sel === key}"${dcBusyOn(d) ? ' aria-disabled="true"' : ''}` : '';
    return `<div class="opt ${cls}"${attrs}>${lead}<div><div class="lab">${pnInl(label)}</div>${desc ? `<div class="desc">${pnInl(desc)}</div>` : ''}</div><div class="meta">${rec ? `<span class="recd">${I('star', 's12')}Recommended</span>` : ''}<span class="mono">${esc(key)}</span></div></div>`;
  });
  if (open && d.custom) {
    const f = dcForm(d.id);
    rows.push(`<div class="opt ${sel === '__other' ? 'on' : ''}" data-dc="opt" data-o="__other" tabindex="0" role="radio" aria-checked="${sel === '__other'}"${dcBusyOn(d) ? ' aria-disabled="true"' : ''}><span class="radio"></span><div class="lab">Other</div><div></div></div>`);
    if (sel === '__other') rows.push(`<div class="dfield tight"><textarea data-dc-field="text" aria-label="Answer"${dcBusyOn(d) ? ' disabled' : ''}>${esc(f.text || '')}</textarea></div>`);
  }
  if (d.state === 'answered' && !known) {
    rows.push(`<div class="opt chosen"><span class="ic st-done lead">${I('circle-check')}</span><div><div class="lab">Other</div><div class="desc">${pnInl(d.text)}</div></div><div></div></div>`);
  }
  return `<div class="sect"><h3>Options</h3><div role="${open ? 'radiogroup' : 'group'}" aria-label="Options">${rows.join('')}</div></div>`;
}

function dcActions(d) {
  const f = dcForm(d.id);
  const lock = dcBusyOn(d) ? ' disabled' : '';
  if (d.state === 'open') {
    if (f.wd) {
      return `<div class="dfield"><label for="wd-${esc(d.id)}">Reason</label><input class="txt" id="wd-${esc(d.id)}" data-dc-field="why" value="${esc(f.why || '')}"${lock}></div><div class="dacts">${dcBtn(d, 'wdgo', ' danger', 'Withdraw', I('ban', 's14'))}<button class="btn" data-dc="wdx"${lock}>Cancel</button></div>`;
    }
    return `<div class="dfield"><label for="rat-${esc(d.id)}">Rationale</label><textarea id="rat-${esc(d.id)}" data-dc-field="rat"${lock}>${esc(f.rat || '')}</textarea></div><div class="dacts">${dcBtn(d, 'answer', ' primary', 'Answer').replace('<button', `<button${dcCanAnswer(d) ? '' : ' disabled'}`)}<button class="btn" data-dc="wd"${lock}>Withdraw</button></div>`;
  }
  const known = d.options.some((o) => o[0] === d.chosen);
  const said = d.state === 'answered'
    ? (known && d.text ? `<div class="sect"><h3>Answer</h3>${md(d.text)}</div>` : '') + (d.rationale ? `<div class="sect"><h3>Rationale</h3>${md(d.rationale)}</div>` : '')
    : `<div class="sect"><h3>Reason</h3>${d.withdrawn_reason ? md(d.withdrawn_reason) : pnDash}</div>`;
  return `${said}<div class="dacts">${dcBtn(d, 'reopen', '', 'Reopen', I('rotate-ccw', 's14'))}</div>`;
}

function dcAttachments(d) {
  if (!d.attachments.length) return '';
  return attachmentRows(d.attachments);
}

// A redraw replaces the panel's nodes: the focused control is found again after it, with its caret.
function dcKeepFocus(d) {
  const a = document.activeElement;
  if (!DC.keep && a?.closest?.('#panel')) {
    const field = a.getAttribute('data-dc-field');
    const opt = a.getAttribute('data-dc') === 'opt' ? a.getAttribute('data-o') : null;
    const sel = field ? `#panel [data-dc-field="${field}"]` : opt ? `#panel [data-dc="opt"][data-o="${opt}"]` : null;
    if (sel) DC.keep = { sel, start: a.selectionStart, end: a.selectionEnd };
  }
  if (DC.after?.id === d.id && DC.after.state === d.state) {
    DC.after = null;
    DC.keep = { sel: '#panel .dtitle', hl: d.id };
  }
  if (!DC.keep || DC.queued) return;
  DC.queued = true;
  Promise.resolve().then(() => {
    const { sel, start, end, hl } = DC.keep;
    DC.keep = null;
    DC.queued = false;
    if (hl) dcHighlight(hl);
    const el = document.querySelector(sel);
    if (!el) return;
    el.focus();
    if (start != null && el.setSelectionRange) el.setSelectionRange(start, end);
  });
}

function dcPanel(d) {
  dcKeepFocus(d);
  const open = d.state === 'open';
  const f = (k, v) => `<span class="k">${k}</span><span class="v">${v}</span>`;
  const facts = (d.spec ? f('Spec', dcSpecChip(d, 'data-act="open"')) : '')
    + (d.holds.length ? f(open ? 'Holds' : 'Held', dcHoldChips(d, 6, 'data-act="open"')) : '')
    + (d.subject && store.estate.nodes[d.subject] ? f('Raised by', dcNodeChip(d.subject, 'data-act="open"')) : '')
    + f('Raised', `<span class="mono">${pnDT(Date.parse(d.raised))}</span>`)
    + (open ? '' : f(d.state === 'withdrawn' ? 'Withdrawn' : 'Answered', `<span class="mono">${pnDT(Date.parse(d.at))}</span>`))
    + (!open && d.by ? f('By', `<span class="mono">${esc(d.by)}</span>`) : '')
    + (d.previous ? f('Previous', `<span class="tag">${pnInl(dcChosen(d, d.previous))}</span>`) : '');
  return `<h2 class="ptitle dtitle" tabindex="-1">${SI(pnDecIcon(d), 's20', DC_LABEL[d.state])}<span>${pnInl(d.question)}</span>${dcPendMark(d, 'intitle')}</h2><div class="facts dfacts">${facts}</div>${d.context ? `<div class="sect"><h3>Context</h3>${md(d.context)}</div>` : ''}${dcOptions(d)}${dcActions(d)}${dcAttachments(d)}`;
}

PANEL_ITEMS.decision = dcPanel;

const dcFind = (id) => store.estate.decisions.find((d) => d.id === id);

// The row is highlighted from the moment the decision shows the new state, which the ops, not
// the write's response, carry.
function dcHighlight(id) {
  DC.hl = id;
  clearTimeout(DC.hlTimer);
  DC.hlTimer = setTimeout(() => {
    DC.hl = null;
    document.querySelectorAll('.drow.hl').forEach((el) => el.classList.remove('hl'));
  }, DC_HL_MS);
  DC.hlTimer.unref?.();
  draw();
}

function dcDone(id, state, act) {
  DC.after = { id, state };
  DC.keep = { sel: `#panel [data-dc="${act}"]` };
  draw();
}

// Changed in place, not redrawn, so the typed text and caret survive. Chrome drops focus from a
// button that becomes disabled, so the clicked one is focused again when the write ends.
function dcBusyPanel(on, act) {
  document.querySelectorAll('#panel [data-dc], #panel [data-dc-field]').forEach((el) => {
    const edit = el.hasAttribute('data-dc-field');
    if (on) el.disabled = true;
    else if (edit || el.getAttribute('data-dc') !== 'answer') el.disabled = false;
    if (el.getAttribute('data-dc') === 'opt') el.toggleAttribute('aria-disabled', on);
  });
  const btn = document.querySelector(`#panel [data-dc="${act}"]`);
  if (!btn) return;
  if (on) btn.setAttribute('aria-busy', 'true');
  else btn.removeAttribute('aria-busy');
  if (on) btn.insertAdjacentHTML('afterbegin', dcSpin());
  else btn.querySelector('.dcspin')?.remove();
}

async function dcWrite(d, act, send, state, onOk) {
  if (dcPending(d)) return;
  DC.busy = { id: d.id, act };
  dcBusyPanel(true, act);
  let ok = false;
  try {
    ok = await send();
  } finally {
    DC.busy = null;
  }
  if (!ok) {
    dcBusyPanel(false, act);
    const answer = document.querySelector('#panel [data-dc="answer"]');
    if (answer && route.item === d.id) answer.disabled = !dcCanAnswer(d);
    document.querySelector(`#panel [data-dc="${act}"]`)?.focus();
    return;
  }
  onOk();
  dcDone(d.id, state, act);
}

const dcAnswer = (d) => {
  const f = dcForm(d.id);
  const sel = dcSelected(d);
  const body = sel === '__other' ? { option: null, text: f.text, rationale: f.rat || '' } : { option: sel, text: '', rationale: f.rat || '' };
  const label = sel === '__other' ? 'Other' : (d.options.find((o) => o[0] === sel) || [])[1];
  return dcWrite(d, 'answer', () => store.answer(d.id, body), 'answered', () => {
    delete DC.form[d.id];
    toast(`Answered with ${label}`, { ok: true });
  });
};
const dcWithdraw = (d) => dcWrite(d, 'wdgo', () => store.withdraw(d.id, dcForm(d.id).why || ''), 'withdrawn', () => delete DC.form[d.id]);
const dcReopen = (d) => dcWrite(d, 'reopen', () => store.reopen(d.id), 'open', () => {});

function dcFormEdit(d, change, focus) {
  Object.assign(dcForm(d.id), change);
  if (focus) DC.keep = { sel: focus };
  renderPanel();
}

function dcPanelAct(el) {
  const d = dcFind(route.item);
  const act = el.getAttribute('data-dc');
  if (DC.busy) return;
  if (act === 'opt') {
    const o = el.getAttribute('data-o');
    dcFormEdit(d, { sel: o }, o === '__other' ? '#panel [data-dc-field="text"]' : `#panel [data-dc="opt"][data-o="${o}"]`);
  } else if (act === 'answer') dcAnswer(d);
  else if (act === 'wd') dcFormEdit(d, { wd: true }, '#panel [data-dc-field="why"]');
  else if (act === 'wdx') dcFormEdit(d, { wd: false, why: '' }, '#panel [data-dc="wd"]');
  else if (act === 'wdgo') dcWithdraw(d);
  else if (act === 'reopen') dcReopen(d);
}

function dcMainAct(el) {
  const act = el.getAttribute('data-dc');
  const id = el.getAttribute('data-id');
  if (act === 'row' || act === 'open') go({ item: id });
  else if (act === 'col') {
    const k = el.getAttribute('data-k');
    DC.shut[k] = !DC.shut[k];
    draw();
  } else if (act === 'clear') {
    DC.filter = {};
    draw();
  } else if (act === 'unfilter') {
    DC.filter[el.getAttribute('data-k')] = false;
    draw();
  } else if (act === 'filter') {
    openFilter(el, {
      groups: dcGroups(),
      on: DC.filter,
      onToggle(key, checked) {
        DC.filter[key] = checked;
        draw();
        // The redraw replaced the trigger the popover is anchored to.
        const trigger = document.querySelector('#main [data-dc="filter"]');
        trigger.setAttribute('aria-expanded', 'true');
        POP.trigger = trigger;
      },
      onClear() {
        DC.filter = {};
        draw();
      },
    });
  }
}

function dcAct(el) {
  if (el.closest('#panel')) dcPanelAct(el);
  else dcMainAct(el);
}

document.addEventListener('click', (e) => {
  const el = e.target.closest?.('#main [data-dc], #panel [data-dc]');
  if (!el) return;
  e.preventDefault();
  dcAct(el);
});

document.addEventListener('keydown', (e) => {
  const el = e.target.closest?.('#main [data-dc], #panel [data-dc]');
  if (!el) return;
  if (e.key === 'Enter' || (e.key === ' ' && el.getAttribute('data-dc') === 'opt')) {
    e.preventDefault();
    dcAct(el);
  }
});

document.addEventListener('input', (e) => {
  const field = e.target.closest?.('#panel [data-dc-field]');
  const d = field && dcFind(route.item);
  if (!d) return;
  dcForm(d.id)[field.getAttribute('data-dc-field')] = field.value;
  const answer = document.querySelector('#panel [data-dc="answer"]');
  if (answer) answer.disabled = !dcCanAnswer(d);
});

const DC_CSS = `
.dpage{padding:20px 32px 32px}
.dtool{display:flex;align-items:center;gap:8px;height:32px;margin-bottom:16px}
.iconbtn.bd{border:1px solid var(--border);width:32px;height:32px}
.iconbtn.bd:not(.on){background:var(--bg)}
.iconbtn.on{background:var(--sel);color:var(--blue)}
.chip.filt{font-family:Geist,system-ui,sans-serif;background:var(--sel);border-color:#C5D5F5}
.chip.filt button{display:inline-grid;place-items:center;color:var(--sec)}
.dempty{padding:48px 0;color:var(--sec);display:flex;flex-direction:column;align-items:center;gap:12px}
.ledger{margin-bottom:24px}
.ledger>h2{font-size:13px;font-weight:500;margin:0 0 8px;padding:8px 4px;display:flex;gap:8px;align-items:center;border-radius:6px}
.ledger>h2 .n{font:500 11px JBM,monospace;color:var(--sec);border:1px solid var(--border);border-radius:10px;height:20px;min-width:20px;padding:0 6px;display:inline-grid;place-items:center}
.ledger>h2,.day{cursor:pointer}.ledger>h2:hover{background:#E7EAEE}.day:hover{background:var(--rule)}
.ledger>h2 .chev,.day .chev{margin-left:auto;display:inline-flex;color:var(--sec)}
.dcard{border:1px solid var(--border);border-radius:8px;margin-bottom:12px;overflow:hidden;background:var(--bg)}
.dcard>:last-child{border-bottom:0}
.day{display:flex;align-items:center;gap:8px;height:40px;padding:0 16px;font-weight:500;border-bottom:1px solid var(--rule);background:var(--alt)}
.day .wd{color:var(--sec);font-weight:400}
.day .cnt{margin-left:auto;font:500 11px JBM,monospace;color:var(--sec);border:1px solid var(--border);background:var(--bg);border-radius:10px;height:20px;min-width:20px;padding:0 6px;display:inline-grid;place-items:center}
.day .cnt+.chev{margin-left:0}
.drow{display:grid;grid-template-columns:16px minmax(0,1fr) auto minmax(48px,auto);align-items:start;gap:12px;padding:12px 16px;border-bottom:1px solid var(--rule);cursor:pointer}
.drow>.ic,.drow>.mono{margin-top:1px}
.drow>.chip{margin-top:-2px}
.drow>.dtime{text-align:right;white-space:nowrap}
.drow:hover{background:var(--alt)}
.drow .q2{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;line-height:1.45}
.drow .l2{display:flex;align-items:center;gap:6px;margin-top:4px;color:var(--sec);min-width:0}
.drow .l2 .ans{min-width:0}
.drow .holds{display:flex;gap:6px;flex-wrap:wrap}
.drow.sel{background:var(--sel)}.drow.hl{background:var(--hl)}
@container (max-width:640px){
.dpage{padding:16px}
.drow{grid-template-columns:16px minmax(0,1fr) auto}
.drow>.chip{grid-column:2;grid-row:2;justify-self:start}
.drow>span:empty{display:none}
.drow>.dtime{grid-column:3;grid-row:1}
}
.dfacts{grid-template-columns:88px minmax(0,1fr);margin:0 0 20px}
.dfacts .chip{max-width:100%}
.dtitle{display:flex;gap:8px}
.dtitle:focus{outline:none}.dtitle:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.opt{display:grid;grid-template-columns:16px minmax(0,1fr) auto;gap:10px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;margin-bottom:8px;cursor:pointer;align-items:start}
.opt.on{border-color:var(--blue);background:var(--sel)}
.opt.chosen{border-color:var(--chosenB);background:var(--chosen);cursor:default}
.opt.muted{cursor:default;color:var(--sec)}
.opt .lead{margin-top:2px}
.opt .lab{font-weight:500}.opt .desc{color:var(--sec);margin-top:2px}
.opt .meta{display:flex;align-items:center;gap:8px;color:var(--sec)}
.recd{display:inline-flex;align-items:center;gap:4px;color:var(--rec);font-weight:500;font-size:12px}
.radio{width:16px;height:16px;border-radius:50%;border:1.5px solid var(--grey);margin-top:2px;display:grid;place-items:center}
.opt.on .radio{border-color:var(--blue)}
.opt.on .radio::after{content:"";width:8px;height:8px;border-radius:50%;background:var(--blue)}
#panel textarea,#panel input.txt{width:100%;font:inherit;border:1px solid var(--border);border-radius:6px;padding:8px 10px;resize:vertical;min-height:60px;color:var(--text)}
#panel input.txt{min-height:32px;height:32px}
.dfield{margin:12px 0}.dfield.tight{margin-top:0}
.dfield label{display:block;color:var(--sec);font-size:12px;font-weight:500;margin-bottom:6px}
.dacts{display:flex;gap:8px;margin-top:16px}
.btn.danger{color:var(--red);border-color:var(--red)}
.btn[aria-busy]{cursor:progress}
.dcspin{animation:dcspin 1s linear infinite}
@keyframes dcspin{to{transform:rotate(360deg)}}
.pend{display:inline-flex;vertical-align:middle;margin-left:8px;color:var(--sec)}
`;

if (document.head) {
  const style = document.createElement('style');
  style.id = 'decisions-css';
  style.textContent = DC_CSS;
  document.head.appendChild(style);
}
