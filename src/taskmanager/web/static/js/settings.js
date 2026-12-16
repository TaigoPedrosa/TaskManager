// The settings modal: every key `tm config` holds, drawn from the settings document, and a write
// through `/api/config` for each key the document lists as editable.

const SETTINGS_TIERS = ['light', 'standard', 'strong'];
const SETTINGS_GATES = ['main', 'parent'];

const settingsNum = (key, unit) => ({ key, kind: 'num', unit });
const settingsStr = (key) => ({ key, kind: 'str' });
const settingsAny = (key) => ({ key, kind: 'any' });

const SETTINGS_SECTIONS = [
  { id: 'dispatch', icon: 'waves', label: 'Dispatch' },
  { id: 'models', icon: 'brain', label: 'Models' },
  { id: 'limits', icon: 'timer', label: 'Limits' },
  { id: 'checks', icon: 'circle-check', label: 'Checks' },
  { id: 'repos', icon: 'git-branch', label: 'Repos' },
  { id: 'estate', icon: 'box', label: 'Estate' },
  { id: 'embeddings', icon: 'sparkles', label: 'Embeddings' },
];

// A gate's and a repository's rows exist once per name the document holds.
const settingsGateRows = (repo, gate) => {
  const at = `repos.${repo}.gates.${gate}`;
  return [settingsAny(`${at}.command`), settingsAny(`${at}.rerun`), settingsStr(`${at}.junit`), settingsStr(`${at}.tests_ran`),
    settingsStr(`${at}.failing_pattern`), settingsNum(`${at}.timeout`, 's'), settingsNum(`${at}.budget`, 's'), settingsNum(`${at}.test_budget`, 's')];
};

const settingsRepoRows = (repo) => {
  const at = `repos.${repo}`;
  return [settingsStr(`${at}.default_branch`), settingsAny(`${at}.remote`), settingsAny(`${at}.push`), { key: `${at}.codegraph`, kind: 'bool' },
    settingsAny(`${at}.after_merge`), settingsAny(`${at}.unlocked_files`), settingsAny(`${at}.migrations`), settingsAny(`${at}.sparse`), settingsAny(`${at}.generated`)];
};

// Each group is `{ heading?, rows }`; the Models section also draws the harness table after its rows.
function settingsGroups(id) {
  if (id === 'dispatch') {
    return [{ rows: ['slots', 'wave_size', 'max_strong', 'max_standard', 'max_light'].map((k) => settingsNum(`dispatch.${k}`)) }];
  }
  if (id === 'models') {
    return [{ rows: [settingsStr('harness'), settingsStr('models.default'), settingsStr('models.merge'), settingsAny('models.strong')] }];
  }
  if (id === 'limits') {
    return [{ rows: [settingsNum('max_fix_rounds.task'), settingsNum('max_fix_rounds.container'), settingsNum('max_merge_attempts'), settingsNum('max_step_failures'),
      settingsNum('max_investigations'), settingsNum('red_target_decision_after', 's'), settingsAny('lease_ttl')] }];
  }
  if (id === 'checks') {
    return [{ rows: [settingsNum('verify_jobs'), settingsNum('verify_timeout', 's'), settingsNum('verify_budget', 's'), settingsNum('condition_ttl', 's'), settingsNum('condition_timeout', 's')] }];
  }
  if (id === 'repos') {
    const repos = SETTINGS.doc?.repos ?? [];
    return [{ rows: [settingsAny('repo_order')] }, ...repos.flatMap((repo) => [
      { heading: repo, rows: settingsRepoRows(repo) },
      ...SETTINGS_GATES.filter((gate) => settingsStored(`repos.${repo}.gates.${gate}`) !== undefined)
        .map((gate) => ({ heading: `${repo} ${gate} gate`, rows: settingsGateRows(repo, gate) })),
    ])];
  }
  if (id === 'estate') {
    return [{ rows: [settingsStr('name'), settingsAny('worktree_dir'), settingsAny('run_wrapper'), settingsAny('sensitive_areas'),
      settingsNum('archive.automatically_after_hours', 'h'), settingsNum('codegraph.cache_commits'), settingsNum('db.busy_timeout', 's')] }];
  }
  return [{ rows: [settingsAny('embeddings.provider'), settingsAny('embeddings.model'), settingsAny('embeddings.base_url'), settingsAny('embeddings.api_key_env'), settingsNum('embeddings.dimensions')] }];
}

const SETTINGS = {
  open: false,
  section: 'dispatch',
  // The last document read, `null` before the first read and after a failed one.
  doc: null,
  error: null,
  // The hash of the document the modal draws, which `meta.config` is compared with.
  seen: null,
  // A field's typed text while it differs from what is stored; a refused field keeps its text here.
  drafts: {},
  errors: {},
  // Keys whose write is in flight, so a blur after Enter sends nothing twice.
  pending: new Set(),
  // Set while the body is rebuilt: the field that loses focus then has not been left.
  painting: false,
};

const settingsAvailable = () => !window.STATIC_DATA;

const settingsSection = (id) => (SETTINGS_SECTIONS.some((x) => x.id === id) ? id : 'dispatch');

// `undefined` is a key the file does not hold; `null` is a stored YAML null. A repository's and a
// harness's keys sit inside their whole mapping.
function settingsStored(key) {
  const stored = SETTINGS.doc?.stored ?? {};
  if (Object.hasOwn(stored, key)) return stored[key];
  const owners = [['repos', SETTINGS.doc?.repos ?? []], ['harnesses', SETTINGS.doc?.harnesses ?? []]];
  for (const [top, names] of owners) {
    const name = names.find((n) => key.startsWith(`${top}.${n}.`));
    if (name === undefined) continue;
    let node = stored[top]?.[name];
    for (const part of key.slice(`${top}.${name}.`.length).split('.')) {
      if (node === null || typeof node !== 'object' || !Object.hasOwn(node, part)) return undefined;
      node = node[part];
    }
    return node;
  }
  return undefined;
}

const settingsText = (key) => {
  const v = settingsStored(key);
  return v == null || typeof v === 'object' ? '' : String(v);
};

const settingsEditable = (key) => Boolean(SETTINGS.doc?.editable.includes(key)) && !SETTINGS.doc.env[key];

// What a field shows: its typed text, else what is stored.
const settingsShown = (key) => (key in SETTINGS.drafts ? SETTINGS.drafts[key] : settingsText(key));

const settingsEdited = (key) => key in SETTINGS.errors || (key in SETTINGS.drafts && SETTINGS.drafts[key] !== settingsText(key));

function settingsTyped(key, text) {
  SETTINGS.drafts[key] = text;
  delete SETTINGS.errors[key];
}

function settingsRevert(key) {
  delete SETTINGS.drafts[key];
  delete SETTINGS.errors[key];
}

async function settingsRead() {
  const result = await store.config();
  if (!SETTINGS.open) return;
  // A field not being edited shows what is read; one being edited keeps its text.
  for (const key of Object.keys(SETTINGS.drafts)) if (!settingsEdited(key)) delete SETTINGS.drafts[key];
  SETTINGS.doc = result.doc ?? null;
  SETTINGS.error = result.error ?? null;
  // A failed read is tried again when the file moves, never on every frame.
  SETTINGS.seen = SETTINGS.doc?.hash ?? store.estate?.meta?.config ?? null;
  if (SETTINGS.error !== null) refusalToast(SETTINGS.error);
  settingsPaint();
}

// Called on every frame the store applies: the document is read again only when the file moved.
function settingsFrame() {
  const hash = store.estate?.meta?.config;
  if (!SETTINGS.open || hash === undefined || hash === SETTINGS.seen) return;
  settingsRead();
}

async function settingsCommit(key) {
  if (SETTINGS.painting || SETTINGS.pending.has(key) || !(key in SETTINGS.drafts)) return;
  const text = SETTINGS.drafts[key].trim();
  if (text === settingsText(key)) {
    settingsRevert(key);
    return;
  }
  await settingsWrite(key, text === '' ? null : text);
}

async function settingsWrite(key, value) {
  SETTINGS.pending.add(key);
  const { ok, detail } = await store.setConfig(key, value);
  SETTINGS.pending.delete(key);
  if (!SETTINGS.open) return;
  if (!ok) {
    SETTINGS.errors[key] = detail;
    settingsPaint();
    return;
  }
  settingsRevert(key);
  toast(`${value === null ? 'Unset' : 'Set'} ${key}`, { ok: true });
  await settingsRead();
}

function settingsFieldHtml(key, kind, unit, n) {
  const lid = `set-k-${n}`;
  const eid = `set-e-${n}`;
  const err = SETTINGS.errors[key];
  const invalid = err ? ` aria-invalid="true" aria-describedby="${eid}"` : '';
  const errHtml = err ? `<div class="err" id="${eid}">${esc(err)}</div>` : '';
  const stored = settingsStored(key) !== undefined;
  if (kind === 'bool') {
    const value = settingsStored(key);
    const group = ['On', 'Off'].map((label) =>
      `<button data-fk="bool:${esc(key)}:${label}" data-bool="${esc(key)}" data-v="${label === 'On'}" aria-pressed="${value === (label === 'On')}">${label}</button>`).join('');
    const unset = stored ? `<button class="fbtn unset" data-fk="unset:${esc(key)}" data-unset="${esc(key)}" aria-label="Unset ${esc(key)}">${I('x')}</button>` : '';
    return `<span class="seg" role="group" aria-labelledby="${lid}"${invalid}>${group}</span>${unset}${errHtml}`;
  }
  const mode = kind === 'num' ? ' inputmode="numeric"' : '';
  const wide = /\.(junit|tests_ran|failing_pattern)$|^(name|harness|models\.(default|merge))$|\.default_branch$/.test(key) ? ' str' : '';
  const input = `<label class="num${wide}"><input type="text" data-fk="key:${esc(key)}" data-key="${esc(key)}" value="${esc(settingsShown(key))}" autocomplete="off" spellcheck="false"${mode} aria-labelledby="${lid}"${invalid}>${unit ? `<span class="unit">${unit}</span>` : ''}</label>`;
  const save = `<button class="fbtn edit" data-fk="save:${esc(key)}" data-save="${esc(key)}" aria-label="Save ${esc(key)}">${I('check')}</button>`;
  const revert = `<button class="fbtn edit" data-fk="revert:${esc(key)}" data-revert="${esc(key)}" aria-label="Revert ${esc(key)}">${I('undo-2')}</button>`;
  const unset = stored ? `<button class="fbtn unset" data-fk="unset:${esc(key)}" data-unset="${esc(key)}" aria-label="Unset ${esc(key)}">${I('x')}</button>` : '';
  return `${input}${save}${revert}${unset}${errHtml}`;
}

function settingsReadOnlyHtml(value) {
  if (value === undefined) return '';
  if (Array.isArray(value)) return `<span class="chips">${value.map((x) => `<span class="chip"><span>${esc(x)}</span></span>`).join('')}</span>`;
  if (value !== null && typeof value === 'object') {
    const rows = Object.entries(value).map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join('');
    return rows ? `<table class="mtbl"><tbody>${rows}</tbody></table>` : '';
  }
  return `<span class="ro-val mono">${esc(value === null ? 'null' : value)}</span>`;
}

function settingsRowHtml({ key, kind, unit }, n) {
  const editable = kind !== 'any' && settingsEditable(key);
  const variable = SETTINGS.doc?.env[key];
  const chip = variable ? `<span class="chip env">${I('terminal')}<span>${esc(variable)}</span></span>` : '';
  const lock = editable ? '' : `<span class="ro" role="img" aria-label="Read only">${I('lock')}</span>`;
  const label = `<span class="k"><span id="set-k-${n}">${esc(key).replace(/\./g, '.<wbr>')}</span>${lock}</span>`;
  const body = editable ? settingsFieldHtml(key, kind, unit, n) : settingsReadOnlyHtml(settingsStored(key));
  return `<div class="setrow${settingsEdited(key) ? ' dirty' : ''}" data-row="${esc(key)}">${label}<div class="v">${body}${chip}</div></div>`;
}

function settingsHarnessTable(n) {
  const names = SETTINGS.doc?.harnesses ?? [];
  if (!names.length) return '';
  const head = SETTINGS_TIERS.map((t) => `<th scope="col">${t}</th>`).join('');
  const rows = names.map((name, i) => {
    const cells = SETTINGS_TIERS.map((tier, j) => {
      const key = `harnesses.${name}.models.${tier}`;
      const cell = `${n}-${i}-${j}`;
      const field = settingsEditable(key)
        ? settingsFieldHtml(key, 'str', '', cell).replace(`aria-labelledby="set-k-${cell}"`, `aria-label="${esc(key)}"`)
        : settingsReadOnlyHtml(settingsStored(key));
      return `<td class="setcell${settingsEdited(key) ? ' dirty' : ''}">${field}</td>`;
    }).join('');
    return `<tr><th scope="row">${esc(name)}</th>${cells}</tr>`;
  }).join('');
  return `<div class="rsec"><h4>harnesses</h4><table class="mtbl htbl"><thead><tr><td></td>${head}</tr></thead><tbody>${rows}</tbody></table></div>`;
}

function settingsBodyHtml(id) {
  if (SETTINGS.error !== null) return `<div class="err" role="alert">${I('circle-alert', 's14')}<span>${esc(SETTINGS.error)}</span></div>`;
  if (SETTINGS.doc === null) return '';
  let n = 0;
  const groups = settingsGroups(id).map((g) =>
    `<div class="rsec">${g.heading ? `<h4>${esc(g.heading)}</h4>` : ''}${g.rows.map((r) => settingsRowHtml(r, `${id}${n++}`)).join('')}</div>`).join('');
  return groups + (id === 'models' ? settingsHarnessTable(id) : '');
}

function settingsModalHtml() {
  const current = SETTINGS_SECTIONS.find((x) => x.id === SETTINGS.section);
  const nav = SETTINGS_SECTIONS.map((x) =>
    `<button data-fk="sec:${x.id}" data-sec="${x.id}"${x.id === SETTINGS.section ? ' class="on" aria-current="true"' : ''}>${I(x.icon, 's14')}${x.label}</button>`).join('');
  return `<div class="mbox2" role="dialog" aria-modal="true" aria-labelledby="set-title">
    <nav class="mnav" aria-label="Settings sections"><h2 id="set-title">Settings</h2>${nav}</nav>
    <div class="mbody"><div class="mhead"><span>${current.label}</span><span class="grow"></span><button class="iconbtn" data-fk="close" data-close aria-label="Close">${I('x')}</button></div>
    <div class="mcont">${settingsBodyHtml(current.id)}</div></div></div>`;
}

// A repaint replaces every node, so the focused control is found again by its `data-fk`.
function settingsPaint() {
  const root = document.getElementById('modal');
  if (!root) return;
  const was = document.activeElement;
  const focus = root.contains(was) ? { fk: was.dataset?.fk, start: was.selectionStart, end: was.selectionEnd } : null;
  const scroll = root.querySelector('.mcont')?.scrollTop ?? 0;
  SETTINGS.painting = true;
  root.innerHTML = SETTINGS.open ? settingsModalHtml() : '';
  const content = root.querySelector('.mcont');
  if (content) content.scrollTop = scroll;
  if (focus?.fk) {
    const el = [...root.querySelectorAll('[data-fk]')].find((e) => e.dataset.fk === focus.fk);
    el?.focus();
    if (el && focus.start != null && el.setSelectionRange) el.setSelectionRange(focus.start, focus.end);
  }
  SETTINGS.painting = false;
}

const SETTINGS_BACKGROUND = ['top', 'main', 'panel'];

function settingsShow(open) {
  const root = document.getElementById('modal');
  if (!root) return;
  root.classList.toggle('on', open);
  root.setAttribute('aria-hidden', String(!open));
  for (const id of SETTINGS_BACKGROUND) document.getElementById(id)?.toggleAttribute('inert', open);
}

function settingsOpen(section) {
  SETTINGS.open = true;
  SETTINGS.section = section;
  SETTINGS.doc = null;
  SETTINGS.error = null;
  SETTINGS.seen = null;
  SETTINGS.drafts = {};
  SETTINGS.errors = {};
  settingsShow(true);
  settingsPaint();
  document.getElementById('modal')?.querySelector('.mnav button.on')?.focus();
  settingsRead();
}

function settingsClose() {
  SETTINGS.open = false;
  settingsShow(false);
  settingsPaint();
  document.getElementById('cog')?.focus();
}

// Called by every redraw with the route's `settings` value.
function syncSettings(section) {
  if (!settingsAvailable() || !section) {
    if (SETTINGS.open) settingsClose();
    return;
  }
  const want = settingsSection(section);
  if (!SETTINGS.open) settingsOpen(want);
  else if (SETTINGS.section !== want) {
    SETTINGS.section = want;
    settingsPaint();
  }
}

function settingsTabbable(root) {
  return [...root.querySelectorAll('button, input')].filter((e) => !e.disabled && e.getClientRects().length > 0);
}

document.addEventListener('click', (event) => {
  const cog = event.target.closest?.('#cog');
  if (cog) {
    go({ settings: route.settings ? null : SETTINGS.section });
    return;
  }
  const root = document.getElementById('modal');
  if (!SETTINGS.open || !root?.contains(event.target)) return;
  if (event.target === root) return go({ settings: null });
  const button = event.target.closest('button');
  if (!button) return;
  const d = button.dataset;
  if (d.close !== undefined) go({ settings: null });
  else if (d.sec) go({ settings: d.sec });
  else if (d.save) settingsCommit(d.save);
  else if (d.revert) {
    settingsRevert(d.revert);
    settingsPaint();
  } else if (d.unset) settingsWrite(d.unset, null);
  else if (d.bool) settingsWrite(d.bool, d.v);
});

// A button that writes must not take the focus from its field first, or the blur would write.
document.addEventListener('mousedown', (event) => {
  if (event.target.closest?.('#modal .fbtn')) event.preventDefault();
});

document.addEventListener('input', (event) => {
  const key = event.target.dataset?.key;
  if (!SETTINGS.open || !key) return;
  settingsTyped(key, event.target.value);
  // The field keeps its place: only the marks around it follow the text.
  event.target.closest('.setrow, .setcell')?.classList.toggle('dirty', settingsEdited(key));
  event.target.closest('.v, .setcell')?.querySelector('.err')?.remove();
  event.target.removeAttribute('aria-invalid');
  event.target.removeAttribute('aria-describedby');
});

document.addEventListener('focusout', (event) => {
  const key = event.target.dataset?.key;
  if (SETTINGS.open && key) settingsCommit(key);
});

document.addEventListener('keydown', (event) => {
  if (!SETTINGS.open) return;
  const root = document.getElementById('modal');
  const key = event.target.dataset?.key;
  if (event.key === 'Enter' && key) {
    event.preventDefault();
    settingsCommit(key);
  } else if (event.key === 'Escape') {
    event.preventDefault();
    if (key && settingsEdited(key)) {
      settingsRevert(key);
      settingsPaint();
    } else go({ settings: null });
  } else if (event.key === 'Tab') {
    const items = settingsTabbable(root);
    const first = items[0];
    const last = items[items.length - 1];
    if (!root.contains(document.activeElement) || (event.shiftKey && document.activeElement === first)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }
});

store.on(settingsFrame);

const SETTINGS_CSS = `
#cog{width:32px;height:32px;display:grid;place-items:center;border-radius:6px;color:var(--sec);flex:none;margin-left:-12px}
#cog:hover,#cog[aria-expanded=true]{background:var(--rule);color:var(--text)}
#modal{position:fixed;inset:0;z-index:60;display:none;place-items:center;background:rgba(27,31,35,.32)}
#modal.on{display:grid}
.mbox2{width:min(880px,calc(100vw - 32px));height:min(640px,calc(100vh - 64px));background:var(--bg);border-radius:12px;display:grid;grid-template-columns:200px minmax(0,1fr);overflow:hidden}
.mnav{border-right:1px solid var(--rule);padding:16px 8px;display:flex;flex-direction:column;gap:2px;background:var(--alt)}
.mnav h2{font-size:14px;margin:0 8px 12px}
.mnav button{display:flex;align-items:center;gap:8px;height:32px;padding:0 10px;border-radius:6px;color:var(--sec);font-weight:500;text-align:left;flex:none}
.mnav button:hover{color:var(--text)}
.mnav button.on{background:var(--bg);color:var(--text);box-shadow:0 0 0 1px var(--border)}
.mbody{display:flex;flex-direction:column;min-height:0;min-width:0}
.mhead{display:flex;align-items:center;gap:8px;height:52px;padding:0 12px 0 24px;border-bottom:1px solid var(--rule);flex:none;font-weight:600;font-size:14px}
.mhead .grow{flex:1}
.mhead .iconbtn{width:32px;height:32px;display:grid;place-items:center;border-radius:6px;color:var(--sec)}
.mhead .iconbtn:hover{background:var(--alt);color:var(--text)}
.mcont{flex:1;overflow:auto;padding:16px 24px 24px}
.mcont>.rsec+.rsec{margin-top:20px}
.rsec h4{margin:0 0 6px;font-size:12px;font-weight:600;color:var(--text)}
.setrow{display:grid;grid-template-columns:200px minmax(0,1fr);gap:12px;align-items:center;min-height:40px;padding:4px 0;border-bottom:1px solid var(--rule)}
.setrow .k{display:flex;align-items:center;gap:6px;color:var(--sec);overflow-wrap:break-word;min-width:0;font:12px JBM,ui-monospace,monospace}
.setrow .k .ro{margin-left:auto;flex:none;display:inline-flex;color:var(--sec)}
.setrow .k .ro svg.i{width:12px;height:12px}
.setrow .v{display:flex;gap:8px;align-items:center;flex-wrap:wrap;min-width:0}
.setrow .v .ro-val{overflow-wrap:anywhere;min-width:0}
.num{display:flex;align-items:center;border:1px solid var(--border);border-radius:6px;background:var(--bg);padding:0 8px;height:32px;width:120px;flex:none}
.num.str{width:240px}
.num:focus-within{border-color:var(--blue)}
.num input{border:0;outline:0;width:100%;min-width:0;padding:0;height:30px;background:transparent;font:12px JBM,ui-monospace,monospace;color:var(--text)}
.num input:focus-visible{outline:0}
.num:has(input:focus-visible){outline:2px solid var(--blue);outline-offset:1px}
.num .unit{color:var(--sec);font-size:12px;margin-left:4px}
.setrow.dirty .num{border-color:var(--blue)}
.num:has(input[aria-invalid=true]){border-color:var(--red)}
.fbtn{display:none;width:28px;height:28px;place-items:center;border-radius:6px;color:var(--sec)}
.fbtn.unset{display:inline-grid}
.dirty .fbtn.unset{display:none}
.dirty .fbtn.edit{display:inline-grid}
.fbtn:hover{background:var(--alt);color:var(--text)}
.err{display:flex;gap:8px;align-items:flex-start;flex-basis:100%;color:var(--red);font-size:12px;overflow-wrap:anywhere}
.seg{display:inline-flex}
.seg button{height:26px;padding:0 12px;border:1px solid var(--border);font-size:12px;font-weight:500;background:var(--bg);color:var(--text)}
.seg button:first-child{border-radius:6px 0 0 6px}
.seg button+button{border-radius:0 6px 6px 0;margin-left:-1px}
.seg button:hover{background:var(--alt)}
.seg button[aria-pressed=true]{background:var(--sel);border-color:var(--blue);color:var(--blue);position:relative}
.seg[aria-invalid=true] button{border-color:var(--red)}
.chips{display:flex;flex-wrap:wrap;gap:6px;min-width:0}
.chip.env{background:var(--code-bg);border-color:#C5D5F5;color:var(--code-fg)}
.mtbl{width:100%;border:1px solid var(--border);border-radius:8px;border-collapse:separate;border-spacing:0;overflow:hidden;table-layout:fixed}
.mtbl td,.mtbl th{padding:6px 10px;font:12px JBM,ui-monospace,monospace;overflow-wrap:anywhere;text-align:left;font-weight:400}
.mtbl tr+tr td,.mtbl tr+tr th{border-top:1px solid var(--rule)}
.mtbl td:first-child,.mtbl th:first-child{width:40%;color:var(--sec);border-right:1px solid var(--rule)}
.htbl thead th{color:var(--sec)}
.htbl td:first-child{width:auto}
.htbl .num{width:100%}
@media (max-width:768px){
  .mbox2{grid-template-columns:1fr;grid-template-rows:auto minmax(0,1fr);height:calc(100vh - 32px)}
  .mnav{flex-direction:row;overflow-x:auto;border-right:0;border-bottom:1px solid var(--rule);padding:8px}
  .mnav h2{display:none}
  .setrow{grid-template-columns:1fr;gap:4px}
  .mcont{padding:12px 16px 20px}
  .num.str{width:100%}
}
`;
if (document.head) {
  const style = document.createElement('style');
  style.textContent = SETTINGS_CSS;
  document.head.appendChild(style);
}
