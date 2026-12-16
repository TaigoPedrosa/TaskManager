const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// Markdown is untrusted section text: it reaches the page only through DOMPurify. Without a
// sanitiser that works in this document it is shown as text, never as markup.
// A relative image source resolves against the page's own path, so a live server serves it
// through /api/file, which only answers an image under the project root. An export has no server:
// it embeds the image into the section itself.
function mdImages(html) {
  if (window.STATIC_DATA || typeof DOMParser === 'undefined') return html;
  // DOMParser output is inert: no image request fires while the sources are rewritten.
  const doc = new DOMParser().parseFromString(html, 'text/html');
  doc.querySelectorAll('img[src]').forEach((img) => {
    const src = img.getAttribute('src');
    if (!/^(https?:|data:|\/assets\/)/i.test(src)) img.setAttribute('src', `/api/file?path=${encodeURIComponent(src)}`);
  });
  return doc.body.innerHTML;
}

function md(src) {
  const text = String(src ?? '');
  const ready = typeof marked !== 'undefined' && typeof DOMPurify !== 'undefined' && DOMPurify.isSupported;
  return `<div class="mdx">${ready ? mdImages(DOMPurify.sanitize(marked.parse(text, { async: false }))) : `<pre>${esc(text)}</pre>`}</div>`;
}

// A live server serves an attachment at /assets; an export holds only the image it embedded.
const attachmentUrl = (a) => (window.STATIC_DATA ? a.data_uri || null : `/assets/${encodeURIComponent(a.asset)}`);

// The attachment list of a node or a decision: an image shows its thumbnail, any other file its name.
function attachmentRows(list) {
  return `<div class="sect"><h3>Attachments<span class="n">${list.length}</span></h3>${list
    .map((a) => {
      const url = (a.mime || '').startsWith('image/') ? attachmentUrl(a) : null;
      const thumb = url ? `<img src="${esc(url)}" alt="${esc(a.caption || a.name || a.asset)}" style="max-width:100%;max-height:160px;margin-top:6px;border-radius:6px">` : '';
      const state = esc(a.source?.state || '');
      return `<div class="crow" style="align-items:start"><span class="ic sec">${I('file', 's14')}</span><div><div class="mono trunc">${esc(a.name || a.asset)}</div>${a.caption ? `<div class="sec">${pnInl(a.caption)}</div>` : ''}${thumb}</div><span class="tag" data-tip="source ${state}">${state}</span></div>`;
    })
    .join('')}</div>`;
}

const I = (name, cls = '') => `<svg class="i ${cls}" viewBox="0 0 24 24" aria-hidden="true">${(window.ICONS || {})[name] || ''}</svg>`;

const STEP_LABEL = { implement: 'Implement', review: 'Review', fix: 'Fix', investigate: 'Investigate', merge: 'Merge', 'merge-target': 'Merge' };
const STATE_LABEL = { 'wait-merge': 'Queued', waiting: 'Waiting on you', held: 'Held', failed: 'Failed', stuck: 'Stuck', done: 'Done', abandoned: 'Abandoned', superseded: 'Superseded', deferred: 'Deferred', ready: 'Ready', blocked: 'Blocked' };
const STLAB = (s) => (s.startsWith('queued-') ? 'Queued' : STATE_LABEL[s] || STEP_LABEL[s] || s);
const STATE_ICON = {
  implement: 'play', review: 'eye', fix: 'wrench', investigate: 'search', merge: 'git-branch', 'wait-merge': 'git-pull-request',
  done: 'circle-check', abandoned: 'circle-x', superseded: 'arrow-right', deferred: 'pause', ready: 'circle-dashed', pending: 'circle-dashed', blocked: 'lock', held: 'hourglass', waiting: 'circle-help',
  failed: 'octagon-x', stuck: 'rotate-ccw', findings: 'flag', withdrawn: 'ban', note: 'message-square-text', edit: 'pencil', running: 'play', queued: 'circle-dashed',
};
const TIER_ICON = { light: 'zap', standard: 'sparkles', strong: 'brain' };

const stateKey = (s) => (s.startsWith('queued-') ? 'queued' : s);

// The icon alone names the state to a screen reader; pass `label` '' where text beside it already does.
function SI(state, cls = '', label = STLAB(state)) {
  const name = label ? ` role="img" aria-label="${esc(label)}"` : '';
  return `<span class="ic st-${esc(stateKey(state))}"${name}>${I(STATE_ICON[stateKey(state)] || 'circle', cls)}</span>`;
}

const stateChip = (state) =>
  `<span class="chip stchip${state === 'ready' ? ' rdy' : ''}">${SI(state, 's14', '')}<span class="trunc">${esc(STLAB(state))}</span></span>`;

// A pinned model id in `route` is the model; a tier name there is only the tier.
function runChip(run) {
  if (!run || !run.harness) return '';
  const model = run.tier ? run.model : run.route || run.model;
  const tip = `${model || 'model not recorded'}${run.tier ? `\n${run.tier} tier` : ''}`;
  return `<span class="run h-${esc(run.harness)}" data-tip="${esc(tip)}" tabindex="0">${run.tier ? I(TIER_ICON[run.tier]) : ''}${esc(run.harness)}</span>`;
}

function waveLabel(waves) {
  const ws = [].concat(waves ?? []);
  if (!ws.length) return '';
  const text = ws.length > 2 ? `${ws[0]}–${ws.at(-1)}` : ws.join(', ');
  return `<span class="wv" data-tip="wave${ws.length > 1 ? 's' : ''} ${ws.join(', ')}">${I('waves')}${text}</span>`;
}

// Popovers, the filter card, the window picker and the tooltip share one open surface each.
const POP = { el: null, trigger: null };
const TIP = { el: null, trigger: null, pinned: false };

function layer(id, cls, role) {
  let el = document.getElementById(id);
  if (!el) {
    el = document.createElement('div');
    el.id = id;
    el.className = cls;
    if (role) el.setAttribute('role', role);
    document.body.appendChild(el);
  }
  return el;
}

const clamp = (v, lo, hi) => Math.max(lo, Math.min(v, hi));

function closePop(restoreFocus = true) {
  const { el, trigger } = POP;
  if (!el) return;
  const hadFocus = el.contains(document.activeElement);
  el.remove();
  trigger.setAttribute('aria-expanded', 'false');
  POP.el = POP.trigger = null;
  if (restoreFocus || hadFocus) trigger.focus();
}

// Opens `html` under `trigger`, or closes it when `trigger` already holds it open. Returns the
// popover element, null when it closed one.
function openPop(trigger, html, { width = 280, label = '' } = {}) {
  if (POP.trigger === trigger) {
    closePop();
    return null;
  }
  closePop(false);
  hideTip();
  const w = Math.min(width, window.innerWidth - 16);
  const el = document.createElement('div');
  el.className = 'pop';
  el.setAttribute('role', 'dialog');
  if (label) el.setAttribute('aria-label', label);
  el.style.width = `${w}px`;
  el.innerHTML = html;
  document.body.appendChild(el);
  const r = trigger.getBoundingClientRect();
  const h = el.getBoundingClientRect().height;
  el.style.left = `${clamp(r.left, 8, window.innerWidth - w - 8)}px`;
  el.style.top = `${r.bottom + 6 + h > window.innerHeight - 8 && r.top - 6 - h >= 8 ? r.top - 6 - h : r.bottom + 6}px`;
  trigger.setAttribute('aria-expanded', 'true');
  POP.el = el;
  POP.trigger = trigger;
  const first = el.querySelector('input, button');
  if (first) first.focus();
  return el;
}

function showTip(trigger, pin = false) {
  const text = trigger.getAttribute('data-tip');
  if (!text) return hideTip();
  if (TIP.pinned && !pin && TIP.trigger !== trigger) return;
  const el = layer('tip', 'tip', 'tooltip');
  el.textContent = text;
  el.style.display = 'block';
  const r = trigger.getBoundingClientRect();
  const { width, height } = el.getBoundingClientRect();
  let x = r.right + 8;
  let y = r.top + r.height / 2 - height / 2;
  if (x + width > window.innerWidth - 8) {
    x = Math.max(8, r.left);
    y = r.bottom + 6;
  }
  if (x + width > window.innerWidth - 8) x = Math.max(8, window.innerWidth - width - 8);
  el.style.left = `${x}px`;
  el.style.top = `${Math.max(4, y)}px`;
  trigger.setAttribute('aria-describedby', 'tip');
  TIP.el = el;
  TIP.trigger = trigger;
  TIP.pinned = TIP.pinned || pin;
}

function hideTip({ unpin = true, restoreFocus = false } = {}) {
  if (!TIP.el) return;
  if (TIP.pinned && !unpin) return;
  TIP.el.style.display = 'none';
  TIP.trigger.removeAttribute('aria-describedby');
  if (restoreFocus) TIP.trigger.focus();
  TIP.el = TIP.trigger = null;
  TIP.pinned = false;
}

// Chips are hand-rendered into `row`; those that do not fit give way to a `+N` chip that opens
// every chip. `cutAt` (model.js) counts how many fit with the `+N` chip's own width.
const ROW_CHIPS = new WeakMap();
function fitChips(row, gap = 6) {
  if (!ROW_CHIPS.has(row)) ROW_CHIPS.set(row, [...row.children].map((c) => c.outerHTML));
  const all = ROW_CHIPS.get(row);
  row.innerHTML = all.join('');
  const chips = [...row.children];
  const fit = cutAt(chips.map((c) => c.getBoundingClientRect().width + gap), row.getBoundingClientRect().width);
  if (fit >= chips.length) return;
  chips.slice(fit).forEach((c) => c.remove());
  const more = document.createElement('button');
  more.className = 'chip more';
  more.textContent = `+${chips.length - fit}`;
  more.setAttribute('aria-haspopup', 'dialog');
  more.addEventListener('click', () => {
    const list = openPop(more, `<div class="chiplist">${all.join('')}</div>`, { width: 360, label: 'All' });
    if (list) list.addEventListener('click', (e) => { if (e.target.closest('button')) closePop(false); });
  });
  row.appendChild(more);
}

// groups: [[title, [[key, label, state, icon]]]]; `on` maps the checked keys to true.
function openFilter(trigger, { groups, on, onToggle, onClear }) {
  const option = ([key, label, state, icon]) => {
    const body = key.startsWith('h:') ? `<span class="run h-${esc(label)}">${esc(label)}</span>`
      : key.startsWith('sp:') ? `<span class="mono trunc">${esc(label)}</span>`
      : `${state ? SI(state, 's14', '') : icon ? `<span class="ic sec">${I(icon, 's14')}</span>` : ''}${esc(label)}`;
    return `<label class="fopt"><input type="checkbox" data-fk="${esc(key)}"${on[key] ? ' checked' : ''}>${body}</label>`;
  };
  const el = openPop(trigger, `${groups.map(([title, opts]) => `<div class="grp"><h4>${esc(title)}</h4>${opts.map(option).join('')}</div>`).join('')}
    <div class="foot"><button class="btn sm" data-clear>Clear filters</button><button class="btn sm" data-done>Done</button></div>`, { label: 'Filter' });
  if (!el) return null;
  el.addEventListener('change', (e) => { if (e.target.closest('[data-fk]')) onToggle(e.target.getAttribute('data-fk'), e.target.checked); });
  el.addEventListener('click', (e) => {
    if (e.target.closest('[data-clear]')) {
      onClear();
      closePop();
    } else if (e.target.closest('[data-done]')) closePop();
  });
  return el;
}

const PRESETS = [['1h', 'Past hour', 60], ['4h', 'Past 4 hours', 240], ['1d', 'Past day', 1440], ['7d', 'Past 7 days', 10080], ['30d', 'Past 30 days', 43200]];
const pad2 = (n) => String(n).padStart(2, '0');
const localInput = (t) => {
  const d = new Date(t);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}T${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
};

// `current` is the preset key or 'custom'; `range` the [from, to] ms the picker starts from.
function openWindowPicker(trigger, { current, range, onPreset, onApply }) {
  const el = openPop(trigger, `<div class="grp">${PRESETS.map(([k, l]) => `<button class="preset${current === k ? ' on' : ''}" data-preset="${k}">${I('clock', 's14')}${esc(l)}</button>`).join('')}</div>
    <div class="grp"><h4>Custom range</h4><div class="pgrid"><input type="datetime-local" data-from aria-label="From" value="${localInput(range[0])}"><input type="datetime-local" data-to aria-label="To" value="${localInput(range[1])}"></div>
    <div class="pfoot"><button class="btn sm primary" data-apply>Apply</button></div></div>`, { label: 'Window' });
  if (!el) return null;
  const [from, to, apply] = [el.querySelector('[data-from]'), el.querySelector('[data-to]'), el.querySelector('[data-apply]')];
  const span = () => [new Date(from.value).getTime(), new Date(to.value).getTime()];
  const sync = () => {
    const [a, b] = span();
    apply.disabled = !(a < b);
  };
  sync();
  el.addEventListener('input', sync);
  el.addEventListener('change', sync);
  el.addEventListener('click', (e) => {
    const preset = e.target.closest('[data-preset]');
    if (preset) {
      onPreset(preset.getAttribute('data-preset'));
      closePop();
    } else if (e.target.closest('[data-apply]')) {
      onApply(...span());
      closePop();
    }
  });
  return el;
}

// The store reports a refused write here with the server's own `detail`.
function refusalToast(detail) {
  const root = document.getElementById('toast-root') || layer('toast-root', '');
  const el = document.createElement('div');
  el.className = 'toast';
  el.setAttribute('role', 'status');
  el.textContent = typeof detail === 'string' ? detail : JSON.stringify(detail);
  root.innerHTML = '';
  root.appendChild(el);
  const timer = setTimeout(() => el.remove(), 6000);
  timer.unref?.();
  return el;
}

const activates = (e) => e.key === 'Enter' || e.key === ' ';

document.addEventListener('mouseover', (e) => {
  const el = e.target.closest?.('[data-tip]');
  if (el) showTip(el);
  else hideTip({ unpin: false });
});
document.addEventListener('focusin', (e) => {
  if (e.target.matches?.('[data-tip]')) showTip(e.target);
});
document.addEventListener('focusout', (e) => {
  if (e.target.matches?.('[data-tip]')) hideTip({ unpin: false });
});
document.addEventListener('click', (e) => {
  const tip = e.target.closest?.('[data-tip]');
  if (tip) showTip(tip, true);
  else hideTip();
  if (POP.el && !POP.el.contains(e.target) && !POP.trigger.contains(e.target)) closePop(false);
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (POP.el) closePop();
    else hideTip({ restoreFocus: true });
  } else if (activates(e) && e.target.matches?.('[data-tip][tabindex]')) {
    e.preventDefault();
    showTip(e.target, true);
  }
});

const KIT_CSS = `
svg.i.s12{width:12px;height:12px}svg.i.s14{width:14px;height:14px}svg.i.s20{width:20px;height:20px}
.ic{display:inline-flex;flex:none}
.sec{color:var(--sec)}
code{font-family:JBM,ui-monospace,monospace;font-size:.92em;color:var(--code-fg);background:var(--code-bg);border-radius:3px;padding:0 3px}
.st-implement,.st-review,.st-fix,.st-merge,.st-wait-merge,.st-running{color:var(--blue)}
.st-investigate{color:var(--held)}
.st-done{color:var(--done)}
.st-waiting,.st-findings{color:var(--needs)}
.st-held{color:var(--held)}
.st-abandoned,.st-superseded,.st-deferred,.st-blocked,.st-ready,.st-pending,.st-withdrawn,.st-note,.st-edit,.st-queued{color:var(--grey)}
.st-failed,.st-stuck{color:var(--red)}
.chip{display:inline-flex;align-items:center;gap:5px;height:24px;padding:0 8px;border:1px solid var(--border);border-radius:12px;background:var(--bg);max-width:240px;font:12px JBM,monospace;white-space:nowrap;flex:none}
.chip>span{overflow:hidden;text-overflow:ellipsis}
button.chip:hover{border-color:var(--grey);background:var(--alt)}
.chip.more{color:var(--sec);font-weight:500}
.chip.stchip{font-family:Geist,system-ui,sans-serif;max-width:100%}
.chip.rdy{background:var(--ready-bg);border-color:var(--ready-bd);color:var(--ready-fg)}.chip.rdy .ic{color:var(--ready-fg)}
.run{display:inline-flex;align-items:center;gap:4px;height:20px;padding:0 6px;border-radius:4px;font:500 11px/1 JBM,monospace;white-space:nowrap;flex:none}
.run svg.i{width:12px;height:12px}
.h-claude-code{color:var(--h-claude-code-fg);background:var(--h-claude-code-bg)}.h-antigravity{color:var(--h-antigravity-fg);background:var(--h-antigravity-bg)}.h-codex{color:var(--h-codex-fg);background:var(--h-codex-bg)}
.h-cursor{color:var(--h-cursor-fg);background:var(--h-cursor-bg)}.h-kiro{color:var(--h-kiro-fg);background:var(--h-kiro-bg)}.h-copilot{color:var(--h-copilot-fg);background:var(--h-copilot-bg)}.h-gemini{color:var(--h-gemini-fg);background:var(--h-gemini-bg)}
.wv{display:inline-flex;align-items:center;gap:3px;font:11px JBM,monospace;color:var(--sec);white-space:nowrap}
.wv svg.i{width:12px;height:12px}
.btn{display:inline-flex;align-items:center;gap:6px;height:32px;padding:0 12px;border:1px solid var(--border);border-radius:6px;background:var(--bg);font-weight:500;white-space:nowrap}
.btn:hover{background:var(--alt)}
.btn.sm{height:26px;padding:0 9px;font-size:12px}
.btn.primary{background:var(--blue);border-color:var(--blue);color:var(--bg)}
.btn:disabled{opacity:.5;cursor:not-allowed}
.tip{position:fixed;z-index:100;pointer-events:none;background:var(--text);color:var(--bg);font:11px/1.4 JBM,monospace;padding:5px 8px;border-radius:4px;white-space:pre;display:none;max-width:min(460px,calc(100vw - 16px))}
.pop{position:fixed;z-index:60;background:var(--bg);border:1px solid var(--border);border-radius:8px;box-shadow:0 8px 24px rgba(27,31,35,.12);padding:12px;max-height:70vh;overflow:auto}
.pop h4{margin:0 0 6px;font-size:12px;font-weight:500;color:var(--sec)}
.pop .grp+.grp{margin-top:10px;padding-top:10px;border-top:1px solid var(--rule)}
.pop .foot{display:flex;justify-content:space-between;margin-top:10px;padding-top:10px;border-top:1px solid var(--rule)}
.pop .pgrid{display:grid;gap:8px}.pop .pfoot{display:flex;justify-content:flex-end;margin-top:10px}
.pop .chiplist{display:flex;flex-wrap:wrap;gap:6px}
.fopt{display:flex;align-items:center;gap:8px;height:28px;padding:0 4px;border-radius:4px;cursor:pointer}
.fopt:hover{background:var(--alt)}
.preset{display:flex;width:100%;height:30px;align-items:center;padding:0 8px;border-radius:4px;gap:8px}
.preset:hover{background:var(--alt)}.preset.on{background:var(--sel);color:var(--blue)}
.pop input[type=datetime-local]{font:12px JBM,monospace;height:30px;border:1px solid var(--border);border-radius:6px;padding:0 6px;width:100%}
input[type=checkbox]{accent-color:var(--blue);width:14px;height:14px;margin:0}
.mdx p{margin:0 0 8px}.mdx ul,.mdx ol{margin:0 0 8px;padding-left:20px}.mdx li{margin:2px 0}.mdx h4{font-size:13px;margin:12px 0 4px}
.mdx pre{font:12px/1.5 JBM,monospace;background:var(--alt);border:1px solid var(--rule);border-radius:6px;padding:8px;overflow:auto;white-space:pre-wrap}
#toast-root{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:110;max-width:calc(100vw - 16px)}
.toast{background:var(--text);color:var(--bg);padding:8px 12px;border-radius:6px;font-weight:500}
`;

if (document.head) {
  const style = document.createElement('style');
  style.id = 'kit-css';
  style.textContent = KIT_CSS;
  document.head.appendChild(style);
}
