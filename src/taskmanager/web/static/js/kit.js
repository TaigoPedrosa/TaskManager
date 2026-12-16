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
const STATE_LABEL = { 'wait-merge': 'Queued', waiting: 'Waiting on you', held: 'Held', failed: 'Failed', stuck: 'Stuck', done: 'Done', abandoned: 'Abandoned', superseded: 'Superseded', deferred: 'Deferred', ready: 'Ready', blocked: 'Blocked', pending: 'Planned' };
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
  // A fixed box shrinks to the room left of its own offset, so measure it from the origin.
  el.style.left = '0px';
  el.style.top = '0px';
  const r = trigger.getBoundingClientRect();
  const { width, height } = el.getBoundingClientRect();
  const edge = 8;
  let x;
  let y;
  if (trigger.closest('#top')) {
    x = r.left + r.width / 2 - width / 2;
    y = r.bottom + 6;
  } else {
    x = r.right + 8;
    y = r.top + r.height / 2 - height / 2;
    if (x + width > window.innerWidth - edge) {
      x = r.left;
      y = r.bottom + 6;
    }
  }
  if (y + height > window.innerHeight - edge && r.top - 6 - height >= edge) y = r.top - 6 - height;
  x = clamp(x, edge, Math.max(edge, window.innerWidth - width - edge));
  y = clamp(y, 4, Math.max(4, window.innerHeight - height - edge));
  el.style.left = `${x}px`;
  el.style.top = `${y}px`;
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

const WIN_UNITS = { m: 'minute', h: 'hour', d: 'day', w: 'week', mo: 'month' };
const WIN_UNIT_KEY = { minute: 'm', minutes: 'm', hour: 'h', hours: 'h', day: 'd', days: 'd', week: 'w', weeks: 'w', month: 'mo', months: 'mo' };
const WIN_MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december'];
const WIN_NAMED = ['today', 'yesterday', 'this week', 'last week', 'this month', 'last month'];

function winRelative(n, u, now) {
  const from = new Date(now);
  if (u === 'm') from.setTime(now - n * 60000);
  else if (u === 'h') from.setTime(now - n * 3600000);
  else if (u === 'd') from.setDate(from.getDate() - n);
  else if (u === 'w') from.setDate(from.getDate() - 7 * n);
  else {
    const day = from.getDate();
    from.setDate(1);
    from.setMonth(from.getMonth() - n);
    from.setDate(Math.min(day, new Date(from.getFullYear(), from.getMonth() + 1, 0).getDate()));
  }
  const minutes = { m: 1, h: 60, d: 1440, w: 10080 }[u];
  const preset = minutes === undefined ? null : (PRESETS.find((x) => x[2] === n * minutes) || [null])[0];
  const word = WIN_UNITS[u] + (n === 1 ? '' : 's');
  return { from: from.getTime(), to: now, live: true, label: n === 1 ? `Past ${word}` : `Past ${n} ${word}`, preset };
}

function winNamed(name, now) {
  const d = new Date(now);
  const y = d.getFullYear();
  const mo = d.getMonth();
  const day = d.getDate();
  const monday = day - ((d.getDay() + 6) % 7);
  const span = {
    today: [new Date(y, mo, day), now],
    yesterday: [new Date(y, mo, day - 1), new Date(y, mo, day)],
    'this week': [new Date(y, mo, monday), now],
    'last week': [new Date(y, mo, monday - 7), new Date(y, mo, monday)],
    'this month': [new Date(y, mo, 1), now],
    'last month': [new Date(y, mo - 1, 1), new Date(y, mo, 1)],
  }[name];
  return { from: +span[0], to: +span[1], live: name === 'today' || name === 'this week' || name === 'this month', label: name[0].toUpperCase() + name.slice(1), preset: null };
}

// A date part is { y, mo, d, h, min, time }; a clock part is { h, min }; a Unix time is { ms }.
function winWhen(s, year) {
  let m = /^(\d{10}|\d{13})$/.exec(s);
  if (m) return { ms: s.length === 10 ? Number(s) * 1000 : Number(s) };
  m = /^(\d{1,2}):(\d{2})$/.exec(s);
  if (m) return { clock: true, h: Number(m[1]), min: Number(m[2]) };
  const time = (t) => (t ? { h: Number(t.split(':')[0]), min: Number(t.split(':')[1]), time: true } : { h: 0, min: 0, time: false });
  m = /^(\d{4})-(\d{2})-(\d{2})(?: (\d{1,2}:\d{2}))?$/.exec(s);
  if (m) return { y: Number(m[1]), mo: Number(m[2]) - 1, d: Number(m[3]), ...time(m[4]) };
  m = /^([a-z]{3,9}) (\d{1,2})(?: (\d{4}))?(?: (\d{1,2}:\d{2}))?$/.exec(s);
  if (m) {
    const mo = WIN_MONTHS.findIndex((name) => name.startsWith(m[1]));
    if (mo < 0) return null;
    return { y: m[3] ? Number(m[3]) : year, mo, d: Number(m[2]), ...time(m[4]) };
  }
  return null;
}

function winInstant(w, endOfDay) {
  if (w.ms !== undefined) return w.ms;
  const t = new Date(w.y, w.mo, w.d + (endOfDay && !w.time ? 1 : 0), w.h, w.min);
  const day = new Date(w.y, w.mo, w.d);
  if (w.h > 23 || w.min > 59 || day.getMonth() !== w.mo || day.getDate() !== w.d) return null;
  return t.getTime();
}

function winAbsolute(text, now) {
  const year = new Date(now).getFullYear();
  const parts = text.split(/\s+(?:-|to)\s+|\s*–\s*/);
  if (parts.length > 2) return null;
  const a = winWhen(parts[0], year);
  if (!a || a.clock) return null;
  let b = null;
  if (parts.length === 2) {
    b = winWhen(parts[1], year);
    if (!b) return null;
    if (b.clock) b = { y: a.y, mo: a.mo, d: a.d, h: b.h, min: b.min, time: true };
  } else if (a.ms !== undefined || a.time) return null;
  const from = winInstant(a, false);
  const to = winInstant(b || a, true);
  if (from === null || to === null || from >= to) return null;
  return { from, to, live: false, label: `${pnDT(from)} – ${pnDT(to)}`, preset: null };
}

// `now` is passed in: the parser reads no clock, so a live window is re-read at each draw.
function parseWindow(text, now) {
  const s = String(text).trim().toLowerCase().replace(/\s+/g, ' ');
  if (!s) return null;
  if (WIN_NAMED.includes(s)) return winNamed(s, now);
  let m = /^(\d+) ?(m|h|d|w|mo)$/.exec(s);
  if (m) return Number(m[1]) > 0 ? winRelative(Number(m[1]), m[2], now) : null;
  m = /^(?:past|last)(?: (\d+))? (minutes?|hours?|days?|weeks?|months?)$/.exec(s);
  if (m) {
    const n = m[1] === undefined ? 1 : Number(m[1]);
    return n > 0 ? winRelative(n, WIN_UNIT_KEY[m[2]], now) : null;
  }
  return winAbsolute(s, now);
}

const CAL_MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
const calDay = (t) => {
  const d = new Date(t);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
};
// Days step on the wall clock, never by 86400000 ms, so a daylight-saving day stays one cell.
const calAdd = (t, n) => {
  const d = new Date(t);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + n).getTime();
};
const calMonday = (t) => calAdd(calDay(t), -((new Date(t).getDay() + 6) % 7));
const calFirst = (t, n = 0) => {
  const d = new Date(t);
  return new Date(d.getFullYear(), d.getMonth() + n, 1).getTime();
};
const calText = (t, now) => {
  const d = new Date(t);
  return `${PN_MON[d.getMonth()]} ${d.getDate()}${d.getFullYear() === new Date(now).getFullYear() ? '' : ` ${d.getFullYear()}`}`;
};

// The window a view's state stands for at `now`: a live custom window is read again from its
// text, a fixed one keeps its stored ends and keeps its name only while the text still reads to them.
function winResolve(w, now) {
  if (w.p !== 'custom') {
    const [, label, minutes] = PRESETS.find((x) => x[0] === w.p);
    return { from: now - minutes * 60000, to: now, label, icon: 'clock' };
  }
  const r = parseWindow(w.text, now);
  if (w.live && r) return { from: r.from, to: r.to, label: r.label, icon: 'calendar' };
  const same = r && r.from === w.from && r.to === w.to;
  return { from: w.from, to: w.to, label: same ? r.label : `${pnDT(w.from)} – ${pnDT(w.to)}`, icon: 'calendar' };
}

// `current` is the preset key or 'custom'; `text` seeds the Range field and `now` is the clock
// the calendar and the string are read against. `onApply` takes `{ text, from, to, live }`; a
// string that reads as a preset reports the key to `onPreset`.
function openWindowPicker(trigger, { current, text, now, onPreset, onApply }) {
  const P = { text, a: null, hover: null, month: 0, focus: null };
  const shade = () => {
    if (P.a !== null) {
      const h = P.hover ?? P.a;
      return [Math.min(P.a, h), Math.max(P.a, h)];
    }
    const r = parseWindow(P.text, now);
    return r ? [calDay(r.from), calDay(r.to - 1)] : null;
  };
  const spanClasses = (t, sel) => {
    if (!sel) return [];
    const [sa, sb] = sel;
    return [t >= sa && t <= sb ? 'in' : '', t === sa || t === sb ? 'edge' : '', t === sa ? 'l' : '', t === sb ? 'r' : ''].filter(Boolean);
  };
  const month = (first, sel, tabbable) => {
    const m = new Date(first).getMonth();
    const days = [];
    for (let t = calMonday(first); days.length < 42; t = calAdd(t, 1)) {
      if (days.length >= 35 && new Date(t).getMonth() !== m) break;
      const d = new Date(t);
      const inMonth = d.getMonth() === m;
      const cls = ['day', inMonth ? '' : 'out', ...spanClasses(t, sel), calDay(now) === t ? 'today' : ''].filter(Boolean);
      days.push(`<button type="button" class="${cls.join(' ')}" data-day="${t}" tabindex="${inMonth && t === tabbable ? 0 : -1}" aria-pressed="${cls.includes('in')}" aria-label="${CAL_MONTHS[d.getMonth()]} ${d.getDate()} ${d.getFullYear()}">${d.getDate()}</button>`);
    }
    return `<div class="month"><div class="mh">${CAL_MONTHS[m]} ${new Date(first).getFullYear()}</div><div class="wk">${['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su'].map((x) => `<span>${x}</span>`).join('')}</div><div class="days">${days.join('')}</div></div>`;
  };
  const cals = () => {
    const first = calFirst(now, -1 + P.month);
    const sel = shade();
    const want = P.focus ?? (sel ? sel[0] : calDay(now));
    const tabbable = want >= first && want < calFirst(first, 2) ? want : first;
    return month(first, sel, tabbable) + month(calFirst(first, 1), sel, tabbable);
  };
  const invalid = () => P.text.trim() !== '' && !parseWindow(P.text, now);
  const body = () => `<div class="grp">${PRESETS.map(([k, l]) => `<button class="preset${current === k ? ' on' : ''}" data-preset="${k}">${I('clock', 's14')}${esc(l)}</button>`).join('')}</div>
    <div class="grp"><div class="calnav"><button type="button" class="iconbtn" data-cal="-1" aria-label="Previous month">${I('chevron-left', 's14')}</button><button type="button" class="iconbtn" data-cal="1" aria-label="Next month">${I('chevron-right', 's14')}</button></div><div class="cals">${cals()}</div></div>
    <div class="grp"><label class="fld"><span>Range</span><input type="text" data-range value="${esc(P.text)}" autocomplete="off" spellcheck="false"${invalid() ? ' aria-invalid="true"' : ''}></label><div class="pfoot"><button class="btn sm primary" data-apply${invalid() || !P.text.trim() ? ' disabled' : ''}>Apply</button></div></div>`;
  const el = openPop(trigger, body(), { label: 'Window', width: 500 });
  if (!el) return null;
  const repaint = (focus) => {
    const field = el.querySelector('[data-range]');
    const at = field.selectionStart;
    el.innerHTML = body();
    if (focus === 'range') {
      const f = el.querySelector('[data-range]');
      f.focus();
      f.setSelectionRange?.(at, at);
    } else if (typeof focus === 'string' && focus.startsWith('nav')) el.querySelector(`[data-cal="${focus.slice(3)}"]`)?.focus();
    else if (focus !== null) (el.querySelector(`.day:not(.out)[data-day="${focus}"]`) || el.querySelector(`[data-day="${focus}"]`))?.focus();
  };
  const apply = () => {
    const r = parseWindow(P.text, now);
    if (!r) return;
    if (r.preset) onPreset(r.preset);
    else onApply({ text: P.text.trim(), from: r.from, to: r.to, live: r.live });
    closePop();
  };
  const pick = (t) => {
    if (P.a === null) {
      P.a = t;
      P.text = calText(t, now);
    } else {
      const [x, y] = [Math.min(P.a, t), Math.max(P.a, t)];
      P.text = x === y ? calText(x, now) : `${calText(x, now)} - ${calText(y, now)}`;
      P.a = null;
    }
    P.hover = null;
    P.focus = t;
  };
  el.querySelector('[data-range]').focus();
  el.addEventListener('input', (e) => {
    if (!e.target.matches?.('[data-range]')) return;
    P.text = e.target.value;
    P.a = null;
    P.focus = null;
    repaint('range');
  });
  el.addEventListener('click', (e) => {
    const preset = e.target.closest('[data-preset]');
    const day = e.target.closest('[data-day]');
    const nav = e.target.closest('[data-cal]');
    if (preset) {
      onPreset(preset.getAttribute('data-preset'));
      closePop();
    } else if (day || nav) {
      // The repaint detaches the clicked button, which the outside-click handler would read as a click outside.
      e.stopPropagation();
      if (day) pick(Number(day.getAttribute('data-day')));
      else P.month += Number(nav.getAttribute('data-cal'));
      repaint(day ? P.focus : `nav${nav.getAttribute('data-cal')}`);
    } else if (e.target.closest('[data-apply]')) apply();
  });
  el.addEventListener('mouseover', (e) => {
    const day = e.target.closest?.('[data-day]');
    if (!day || P.a === null) return;
    const t = Number(day.getAttribute('data-day'));
    if (t === P.hover) return;
    P.hover = t;
    // Buttons stay in place: replacing one between press and release would drop the click.
    const sel = shade();
    el.querySelectorAll('.day').forEach((b) => {
      const on = spanClasses(Number(b.getAttribute('data-day')), sel);
      ['in', 'edge', 'l', 'r'].forEach((c) => b.classList.toggle(c, on.includes(c)));
      b.setAttribute('aria-pressed', String(on.includes('in')));
    });
  });
  el.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && e.target.matches?.('[data-range]')) {
      e.preventDefault();
      apply();
      return;
    }
    const day = e.target.closest?.('[data-day]');
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[e.key];
    if (!day || step === undefined) return;
    e.preventDefault();
    const t = calAdd(Number(day.getAttribute('data-day')), step);
    const first = calFirst(now, -1 + P.month);
    if (t < first) P.month -= 1;
    else if (t >= calFirst(first, 2)) P.month += 1;
    P.focus = t;
    repaint(t);
  });
  return el;
}

// `ok` marks a confirmation with a check; a refusal or a failure draws the same toast without it.
function toast(text, { ok = false } = {}) {
  const root = document.getElementById('toast-root') || layer('toast-root', '');
  const el = document.createElement('div');
  el.className = 'toast';
  el.setAttribute('role', 'status');
  el.setAttribute('aria-live', 'polite');
  el.innerHTML = `${ok ? I('check') : ''}<span></span>`;
  el.lastChild.textContent = text;
  root.innerHTML = '';
  root.appendChild(el);
  const timer = setTimeout(() => el.remove(), 4000);
  timer.unref?.();
  return el;
}

// The store reports a refused write here with the server's own `detail`.
function refusalToast(detail) {
  return toast(typeof detail === 'string' ? detail : JSON.stringify(detail), { ok: false });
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
.btn:disabled{color:var(--faint);cursor:not-allowed}
.btn.primary:disabled{background:var(--rule);border-color:var(--border);color:var(--faint);opacity:1;cursor:not-allowed}
.tip{position:fixed;z-index:100;pointer-events:none;background:var(--text);color:var(--bg);font:11px/1.4 JBM,monospace;padding:5px 8px;border-radius:4px;white-space:pre-wrap;overflow-wrap:anywhere;display:none;max-width:min(360px,calc(100vw - 16px))}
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
.pop .cals{display:flex;gap:20px}
.pop .calnav{display:flex;justify-content:space-between;height:0;position:relative;z-index:1}
.pop .month{width:224px}
.pop .mh{height:28px;text-align:center;font-weight:500;line-height:28px}
.pop .wk{display:grid;grid-template-columns:repeat(7,32px);color:var(--sec);font-size:11px;text-align:center;height:24px;line-height:24px}
.pop .days{display:grid;grid-template-columns:repeat(7,32px)}
.pop .day{height:32px;width:32px;display:grid;place-items:center;font:12px JBM,monospace;border-radius:0}
.pop .day:hover{background:var(--rule)}
.pop .day.out{color:var(--sec)}
.pop .day.in{background:var(--sel)}
.pop .day.edge{background:var(--blue);color:var(--bg)}
.pop .day.edge.l{border-radius:6px 0 0 6px}.pop .day.edge.r{border-radius:0 6px 6px 0}.pop .day.edge.l.r{border-radius:6px}
.pop .day.today:not(.edge){box-shadow:inset 0 0 0 1.5px var(--grey);border-radius:6px}
.pop .fld{display:flex;flex-direction:column;gap:4px;font-size:12px;font-weight:500;color:var(--sec)}
.pop .fld input{font:12px JBM,monospace;height:32px;border:1px solid var(--border);border-radius:6px;padding:0 8px;color:var(--text);background:var(--bg)}
.pop .fld input[aria-invalid="true"]{border-color:var(--red);box-shadow:0 0 0 1px var(--red)}
.pop .fld input:focus-visible,.pop .day:focus-visible{outline:2px solid var(--blue);outline-offset:1px}
@media (max-width:700px){.pop .cals{flex-direction:column}}
input[type=checkbox]{accent-color:var(--blue);width:14px;height:14px;margin:0}
.mdx p{margin:0 0 8px}.mdx ul,.mdx ol{margin:0 0 8px;padding-left:20px}.mdx li{margin:2px 0}.mdx h4{font-size:13px;margin:12px 0 4px}
.mdx pre{font:12px/1.5 JBM,monospace;background:var(--alt);border:1px solid var(--rule);border-radius:6px;padding:8px;overflow:auto;white-space:pre-wrap}
#toast-root{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:110;max-width:min(480px,calc(100vw - 32px));width:max-content}
.toast{display:flex;align-items:center;gap:8px;background:#1B1F23;color:#fff;font-size:13px;font-weight:400;padding:10px 14px;border-radius:8px;box-shadow:0 6px 20px rgba(0,0,0,.18);max-width:min(480px,calc(100vw - 32px));overflow-wrap:anywhere;animation:toast-in .15s ease-out}
.toast svg.i{color:#7EE2A8;flex:none}
@keyframes toast-in{from{opacity:0}to{opacity:1}}
@media (prefers-reduced-motion:reduce){.toast{animation:none}}
`;

if (document.head) {
  const style = document.createElement('style');
  style.id = 'kit-css';
  style.textContent = KIT_CSS;
  document.head.appendChild(style);
}
