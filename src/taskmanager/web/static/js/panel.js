// The item panel: one slide-over for the route's `item`, whatever the view. Each item kind draws
// itself through PANEL_ITEMS; decisions.js adds `decision`.
const PN = { item: null, opener: null, events: {}, asked: new Set(), ready: false };
const PN_MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

const pnT = (t) => `${pad2(new Date(t).getHours())}:${pad2(new Date(t).getMinutes())}`;
const pnDT = (t) => `${PN_MON[new Date(t).getMonth()]} ${new Date(t).getDate()} ${pnT(t)}`;
const pnMs = (iso) => (iso ? Date.parse(iso) : null);

function pnDur(ms) {
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  return h < 24 ? `${h}h ${pad2(m % 60)}m` : `${Math.floor(h / 24)}d ${h % 24}h`;
}

// A landing finding is a verify report: its backticks and asterisks are test output, not markup.
const pnBreaks = (f) => (f.source === 'merge' ? `<div style="white-space:pre-wrap">${esc(f.breaks)}</div>` : `<div>${pnInl(f.breaks)}</div>`);
const pnInl = (s) => esc(s).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
const pnTitleCase = (key) => key.charAt(0).toUpperCase() + key.slice(1).replace(/_/g, ' ');
const pnDash = '<span class="sec">—</span>';

const pnWspan = (sp) => (sp ? pnWavesChip(sp) : '');
const pnWavesChip = ([a, b]) => `<span class="wv" data-tip="waves ${a === b ? a : `${a} to ${b}`}">${I('waves')}${a === b ? a : `${a}–${b}`}</span>`;
const pnSegbar = (f, n = 16) => `<span class="segs">${Array.from({ length: n }, (_, i) => `<i class="${i < Math.round(f * n) ? 'g' : ''}"></i>`).join('')}</span>`;
const pnDecIcon = (d) => (d.state === 'open' ? 'waiting' : d.state === 'withdrawn' ? 'withdrawn' : 'done');

const pnBody = (id) => store.body(id) || {};

function pnTabs(list) {
  const cur = list.find(([k]) => k === route.tab) ? route.tab : list[0][0];
  const html = `<div class="tabs" role="tablist">${list
    .map(([k, label, n]) => `<button role="tab" aria-selected="${k === cur}" class="${k === cur ? 'on' : ''}" data-act="tab" data-k="${k}">${label}${n ? `<span class="n">${n}</span>` : ''}</button>`)
    .join('')}</div>`;
  return [cur, html];
}

function pnRows(items, draw) {
  return items.length ? items.map(draw).join('') : pnDash;
}

// `tag` marks a decision row: only a decision holds a node's merge alone.
function pnRow(id, ctx, tag = '') {
  const E = store.estate;
  const n = E.nodes[id];
  if (!n) {
    const d = E.decisions.find((x) => x.id === id);
    return d ? `<button class="rrow" data-act="open" data-id="${esc(d.id)}">${SI(pnDecIcon(d))}<span class="id mono trunc">${esc(d.slug)}</span><span class="trunc">${pnInl(d.question)}</span>${tag ? `<span class="tag">${esc(tag)}</span>` : '<span></span>'}</button>` : '';
  }
  return `<button class="rrow" data-act="open" data-id="${esc(id)}">${SI(nodeState(n))}<span class="id mono trunc" data-tip="${esc(id)}">${esc(rel(id, ctx))}</span><span class="trunc">${esc(n.title)}</span>${pnWspan(span(n))}</button>`;
}

// A node's ledger events from the `item` window, which also holds the previous item's until the
// answer for this one arrives.
function pnEventsOf(id) {
  const E = store.estate;
  const inside = (node) => node && E.nodes[node] && (node === id || ancestors(node).includes(id));
  return (store.windows.item?.events || []).filter((e) => inside(e.node));
}

function pnEventRow(e, withId) {
  const r = e.run ? E_RUN(e.run) : null;
  const d = r && r.end && r.end_ev === e.id ? pnDur(Date.parse(r.end) - Date.parse(r.start)) : '';
  return `<button class="erow${withId ? '' : ' noid'}${route.item === e.id ? ' sel' : ''}" data-act="open" data-id="${esc(e.id)}"><span class="mono sec">${withId ? pnT(Date.parse(e.t)) : pnDT(Date.parse(e.t))}</span>${SI(e.state, '', '')}${withId ? `<span class="id mono trunc" data-tip="${esc(e.node || '')}">${esc(e.node || '')}</span>` : ''}<span class="trunc">${esc(e.title)}</span><span class="mono sec">${d}</span></button>`;
}
const E_RUN = (id) => store.estate.runs.find((r) => r.id === id);

function pnWaitCycle(b) {
  const cycle = b.wait_cycle;
  if (!cycle) return '';
  return `<div class="sect" data-part="wait_cycle"><h3>Wait cycle<span class="n">${cycle.length - 1}</span></h3>${cycle.map((id) => pnRow(id)).join('')}</div>`;
}

function pnNotes(notes) {
  if (!notes.length) return '';
  return `<div class="sect"><h3>Notes<span class="n">${notes.length}</span></h3>${notes
    .map((x, i) => `<div class="crow" style="grid-template-columns:28px minmax(0,1fr);align-items:start"><span class="mono sec">${i + 1}</span><div>${md(x)}</div></div>`)
    .join('')}</div>`;
}

function pnDecisions(decisions) {
  if (!decisions.length) return '';
  return `<div class="sect"><h3>Decisions<span class="n">${decisions.length}</span></h3>${decisions
    .map((d) => `<div class="crow" style="grid-template-columns:minmax(0,1fr);align-items:start"><div><div>${pnInl(d.question)}</div><div class="mono sec">${esc(d.id)}${d.stage === 'merge' ? ' · merge' : ''}</div><div class="ans"><span class="sec">${esc(d.label)}</span></div>${d.note ? md(d.note) : ''}</div></div>`)
    .join('')}</div>`;
}

const PN_MAIN = ['objective', 'acceptance', 'context'];

function pnSections(sections, main = true) {
  const by = (k) => sections.find((s) => s.key === k);
  const lead = main ? PN_MAIN.map(by).filter(Boolean) : [];
  const rest = sections.filter((s) => !(main && PN_MAIN.includes(s.key)));
  return [...lead, ...rest].map((s) => `<div class="sect"><h3>${esc(pnTitleCase(s.key))}</h3>${md(s.content)}</div>`).join('');
}

function pnAttachments(id) {
  const list = pnBody(id).node?.frontmatter?.attachments || [];
  if (!list.length) return '';
  return attachmentRows(list);
}

function pnConditions(conds) {
  if (!conds.length) return '';
  const icon = (c) => (c.last_result == null ? 'pending' : c.last_result === 0 ? 'done' : 'failed');
  return `<div class="sect"><h3>Conditions<span class="n">${conds.length}</span></h3>${conds
    .map((c) => `<div class="crow" style="align-items:start">${SI(icon(c))}<div><div>${pnInl(c.needs)}</div><div class="mono sec trunc" data-tip="${esc(c.command)}">${esc(c.command)}</div></div><span class="tag">${esc(c.stage)}</span></div>`)
    .join('')}</div>`;
}

function pnStripTip(c, b) {
  if (c.cur && b.lease) {
    const claim = b.lease.claim_ready_at === null ? '\nclaim running' : b.lease.claim_ready_at ? `\nclaim ready ${pnT(Date.parse(b.lease.claim_ready_at))}` : '';
    return `held by ${b.lease.agent_id}\nlast heartbeat ${pnT(Date.parse(b.lease.last_heartbeat))}${claim}`;
  }
  const job = (b.jobs || []).filter((x) => x.kind === 'merge').at(-1);
  if (c.k === 'merge' && job) {
    const l = mdlLanding(job, store.now());
    const stamps = [['started', l.s], ['ended', l.e]].filter(([, t]) => t !== null).map(([name, t]) => `\n${name} ${pnDT(t)}`);
    const times = [['active', l.active], ['parked', l.parked], ['gate', l.gate], ['lock', l.lock]].filter(([, ms]) => ms !== null).map(([name, ms]) => `\n${name} ${pnDur(ms)}`);
    const phases = l.phases.map((p) => `\n${p.k} ${p.e === null ? 'open' : pnDur(p.e - p.s)}${p.outcome ? ` ${p.outcome.replace(/_/g, ' ')}` : ''}`);
    return `merge ${job.state.replace(/_/g, ' ')}\nstep ${job.step || '—'}${stamps.join('')}${times.join('')}${phases.join('')}`;
  }
  return '';
}

function pnStrip(t) {
  const b = pnBody(t.id);
  const cells = stripCells(t);
  if (!cells.length) return '';
  const c2 = (c) => {
    const target = (b.node?.base_chain || []).at(-1) || '';
    if (c.k === 'merge-target') return `<span class="mono sec trunc" data-tip="merges into ${esc(target)}">${esc(target)}</span>`;
    const flag = c.findings ? `<span class="ic st-findings mono" style="gap:2px;align-items:center;font-size:11px" data-tip="open findings">${I('flag', 's12')}${c.findings}</span>` : '';
    const into = c.k === 'merge' ? `<span class="mono sec trunc" data-tip="merges into ${esc(c.into)}">${esc(c.into === t.id ? target : c.into)}</span>` : runChip(c.run);
    return flag + into + (c.rounds > 1 ? `<span class="rounds">×${c.rounds}</span>` : '');
  };
  return `<div class="strip" style="grid-template-columns:repeat(${cells.length},minmax(min-content,1fr))">${cells
    .map((c) => {
      const tip = pnStripTip(c, b);
      return `<div class="cell${c.cur ? ' cur' : ''}"${tip ? ` data-tip="${esc(tip)}" tabindex="0"` : ''}><div class="c1">${SI(c.s, 's14')}<span class="nm">${STEP_LABEL[c.k]}</span>${waveLabel([...new Set(c.waves)].filter((w) => w != null))}</div><div class="c2">${c2(c)}</div></div>`;
    })
    .join('')}</div>`;
}

// What holds a task: the decisions it waits on, the lease its step runs under, a landing job in flight
// and a command its step runs detached.
function pnHeld(t) {
  const b = pnBody(t.id);
  const chips = openDecsFor(t.id).map((d) => `<button class="chip" data-act="open" data-id="${esc(d.id)}">${SI('waiting', 's14', '')}<span>${esc(d.slug)}</span></button>`);
  if (b.lease) {
    chips.push(`<span class="chip">${SI(t.sched.find((x) => x[2] === 'running')?.[1] || 'held', 's14', '')}<span>${esc(b.lease.agent_id)}</span></span>`);
    chips.push(`<button class="btn sm heldb" data-act="takeback" data-id="${esc(t.id)}">Take back</button>`);
  }
  for (const j of (b.jobs || []).filter((x) => x.state === 'running' || x.state === 'needs_agent')) {
    if (j.kind === 'command') chips.push(`<span class="chip" data-tip="${esc(j.id)}">${SI('running', 's14', '')}<span class="mono trunc">${esc(j.result.command.join(' '))}</span></span>`);
    else chips.push(`<span class="chip" data-tip="${esc(j.id)}">${SI('merge', 's14', '')}<span>${esc(j.state.replace(/_/g, ' '))}</span></span>`);
  }
  return chips.length ? `<div class="facts"><span class="k">Held by</span><span class="v">${chips.join('')}</span></div>` : '';
}

function pnBlockers(n) {
  const list = n.blocked_by || [];
  if (!list.length) return '';
  const chips = list.map(([id, kind, title]) => `<button class="chip" data-act="open" data-id="${esc(id)}" data-blocker="${esc(kind)}"${title ? ` data-tip="${esc(title)}"` : ''}>${store.estate.nodes[id] ? SI(nodeState(store.estate.nodes[id]), 's14', '') : ''}<span>${esc(id)}</span><span class="tag">${esc(kind)}</span></button>`);
  return `<div class="facts"><span class="k">Blocked by</span><span class="v">${chips.join('')}</span></div>`;
}

function pnInvestigation(n) {
  if (!n.investigations && !n.resume_at) return '';
  const rows = [['Investigations', `<span class="mono">${n.investigations}</span>`]];
  if (n.resume_at) rows.push(['Resumes at', `<span class="mono">${esc(n.resume_at)}</span>`]);
  return `<div class="facts">${rows.map(([k, v]) => `<span class="k">${k}</span><span class="v">${v}</span>`).join('')}</div>`;
}

// A fix that disputed a blocking finding lands only after a review reads the dispute.
function pnDispute(n) {
  if (!pnBody(n.id).node?.fix_disputed) return '';
  return '<div class="facts"><span class="k">Dispute</span><span class="v">awaiting re-review</span></div>';
}

// A sync an agent resolved after the approve is reviewed, each merge alone, before the merge.
function pnResync(n) {
  const at = Object.entries(pnBody(n.id).node?.resync || {});
  if (!at.length) return '';
  const merges = at.flatMap(([repo, shas]) => shas.map((sha) => `${at.length > 1 ? `${repo} ` : ''}${sha.slice(0, 7)}`));
  return `<div class="facts"><span class="k">Resolved sync</span><span class="v"><span class="mono">${esc(merges.join(' · '))}</span> awaiting re-review</span></div>`;
}

// The commit each repository's branch stood at when the finding was filed; only a later commit closes it.
function pnFindingTip(tip) {
  const at = Object.entries(tip || {});
  if (!at.length) return '';
  return `<div class="mono sec">${at.map(([repo, sha]) => `<span data-tip="${esc(`filed at ${repo} ${sha}`)}">${esc(at.length > 1 ? `${repo} ` : '')}${esc(sha.slice(0, 7))}</span>`).join(' · ')}</div>`;
}

// The owner's ruling on a finding and the decision that carried it; no later review files or reopens it.
function pnFindingRuling(f) {
  if (!f.ruling) return '';
  return `<div class="ans" data-ruling="${esc(f.ruling)}"><span class="sec">Ruled</span> ${esc(f.ruling)} <span class="mono sec">${esc(f.ruled_by)}</span></div>`;
}

function pnFindings(b) {
  const steps = b.steps || [];
  const done = steps.filter((s) => s.action === 'review' && s.round != null).length;
  const groups = [];
  for (const f of b.findings || []) {
    const s = steps.find((x) => (x.items || []).some((i) => i.kind === 'raised' && i.number === f.number));
    const key = s?.start_id ?? '';
    let g = groups.find((x) => x.key === key);
    if (!g) {
      const label = !s ? 'Review' : s.action === 'review' ? `Review round ${s.round ?? done + 1}` : s.action === 'merge' ? 'Merge' : STEP_LABEL[s.action] || s.action;
      groups.push((g = { key, label, at: s ? Date.parse(s.started) : null, items: [] }));
    }
    g.items.push(f);
  }
  const icon = (f) => (f.state === 'closed' ? 'done' : f.state === 'disputed' ? 'withdrawn' : 'findings');
  return (
    groups
      .map((g) => `<div class="sect"><h3>${esc(g.label)}${g.at ? `<span class="mono" style="font-weight:400">${pnDT(g.at)}</span>` : ''}<span class="n">${g.items.length}</span></h3>${g.items
        .map((f) => `<div class="crow" style="grid-template-columns:16px 28px minmax(0,1fr) auto;align-items:start">${SI(icon(f))}<span class="mono sec">${f.number}</span><div style="min-width:0">${pnBreaks(f)}${f.at ? `<div class="mono sec trunc" data-tip="${esc(f.at)}">${esc(f.at)}</div>` : ''}${pnFindingTip(f.tip)}${f.answer ? `<div class="ans"><span class="sec">${f.state === 'disputed' ? 'Disputed' : 'Answer'}</span> ${pnInl(f.answer)}</div>` : ''}${pnFindingRuling(f)}</div><span class="tag">${esc(f.severity)}</span></div>`)
        .join('')}</div>`)
      .join('') || pnDash
  );
}

// A key's mode: a lock for exclusive, layers for shared, which only adds children to its scope.
const pnMode = (mode) => `<span class="ic sec mode" data-tip="${esc(mode)}">${I(mode === 'shared' ? 'layers' : 'lock', 's14')}</span>`;

// A row is [path, fresh, [[scope, mode], ...]]; only the path is split, since a heading may hold '/'.
function pnFiles(t) {
  const files = t.files || [];
  const dirs = {};
  files.forEach(([p, fresh, scopes]) => {
    const i = p.lastIndexOf('/');
    (dirs[p.slice(0, i + 1) || './'] ??= []).push([p.slice(i + 1), fresh, scopes]);
  });
  const fresh = files.filter((f) => f[1]).length;
  const head = `<div class="frow">${t.repo ? `<span class="mono" data-tip="repository">${esc(t.repo)}</span><span class="ic sec">${I('chevron-right', 's12')}</span>` : ''}${I('git-branch', 's14')}<span class="mono trunc">${esc(t.branch)}</span><button class="iconbtn" data-act="copy" data-v="${esc(t.branch)}" aria-label="Copy branch">${I('copy', 's14')}</button><span style="flex:1"></span>${fresh ? `<span class="mono st-done ic" style="gap:3px;align-items:center" data-tip="new">${I('file-plus', 's14')}${fresh}</span>` : ''}${files.length - fresh ? `<span class="mono sec ic" style="gap:3px;align-items:center;margin-left:8px" data-tip="changed">${I('file', 's14')}${files.length - fresh}</span>` : ''}</div>`;
  const scopeRows = (scopes) => scopes
    .filter(([scope]) => scope)
    .map(([scope, mode]) => `<div class="frow scope">${pnMode(mode)}<span class="mono trunc">${esc(scope)}</span></div>`)
    .join('');
  const tree = Object.entries(dirs)
    .map(([d, fs]) => `<div class="frow dir">${I('folder', 's14')}<span class="mono trunc">${esc(d)}</span></div>${fs
      .map(([n, isNew, scopes]) => {
        const whole = scopes.find(([scope]) => !scope);
        return `<div class="frow file">${isNew ? `<span class="ic st-done" data-tip="new">${I('file-plus', 's14')}</span>` : `<span class="ic sec" data-tip="changed">${I('file', 's14')}</span>`}<span class="mono trunc">${esc(n)}</span>${whole ? pnMode(whole[1]) : ''}</div>${scopeRows(scopes)}`;
      })
      .join('')}`)
    .join('');
  const att = pnAttachments(t.id);
  return head + tree + (att ? `<div style="margin-top:20px">${att}</div>` : '');
}

const pnLastState = (last) => (last ? (last.passed ? 'done' : 'failed') : 'pending');

// A row's last run: the commit it read, marked when that commit holds the task's own work.
function pnLastRun(last) {
  if (!last) return '';
  const sha = last.commit_sha ? last.commit_sha.slice(0, 7) : '—';
  const where = last.on_own_branch ? 'own branch' : 'base';
  const took = last.seconds == null ? '' : `<span class="mono sec">${esc(last.seconds.toFixed(1))} s</span>`;
  return `<span class="mono sec" data-tip="${esc(`${where} · ${last.ran_by} · ${pnDT(Date.parse(last.ran_at))}`)}">${esc(sha)}</span>${took}`;
}

function pnChecks(b) {
  const verifs = b.verifications || [];
  const runs = verifs.map((v) => v.last).filter(Boolean);
  const newest = runs.reduce((a, r) => (a && a > r.ran_at ? a : r.ran_at), null);
  const state = runs.some((r) => !r.passed) ? 'failed' : runs.length === verifs.length ? 'done' : 'pending';
  return (
    `<div class="sect"><h3>Verifications${newest ? `<span class="ic st-${state}" style="gap:4px;align-items:center;font-weight:400">${I(STATE_ICON[state], 's14')}<span class="mono">${pnDT(Date.parse(newest))}</span></span>` : ''}</h3>${
      verifs.map((v) => `<div class="crow">${SI(pnLastState(v.last))}<span class="mono trunc" data-tip="${esc(v.target_path)}">${esc(v.target_path)}</span><span class="sec">${esc(v.verification_type.replace(/_/g, ' '))}</span>${pnLastRun(v.last)}</div>`).join('') || pnDash
    }</div>` +
    pnConditions(b.conditions || [])
  );
}

// A job's time reads in the landing table's own words, empty where the record holds none.
function pnJobPart(q) {
  const ok = q.timedOut
    ? `<span class="ic st-failed" data-tip="timed out">${I('timer-off', 's14')}</span>`
    : q.ok === true
      ? `<span class="ic st-done">${I('circle-check', 's14')}</span>`
      : q.ok === false
        ? `<span class="ic st-failed">${I('octagon-x', 's14')}</span>`
        : `<span class="ic st-pending">${I('circle-dashed', 's14')}</span>`;
  const tags = [q.served, q.lock].filter(Boolean).map((x) => `<span class="tag">${esc(x)}</span>`).join('');
  return `<div class="jpt">${ok}<span class="trunc">${esc(lkPart(q.name)[0])}</span><span style="display:flex;gap:4px">${tags}</span><span class="mono">${stDurS(q.ms)}</span></div>`;
}

function pnJob(j) {
  if (j.kind !== 'merge') {
    return `<div class="job"><div class="jh">${stLandIcon(j.state)}<span class="mono">${esc(j.id)}</span><span class="tag">${esc(j.kind)}</span><span style="flex:1"></span><span class="mono sec">${j.heartbeat ? pnDT(Date.parse(j.heartbeat)) : ''}</span></div></div>`;
  }
  const now = store.now();
  const l = mdlLanding(j, now);
  const end = (p) => p.e ?? (j.state === 'running' ? now : p.s);
  const stop = l.e ?? now;
  const len = Math.max(1, stop - (l.s ?? stop));
  const x = (t) => ((t - l.s) / len) * 100;
  const segs = l.phases.flatMap((p, i) => {
    const out = [[p.s, end(p), p.k]];
    if (p.outcome === 'needs_agent' && p.e !== null) out.push([p.e, l.phases[i + 1]?.s ?? l.e ?? now, 'parked']);
    return out;
  });
  const fig = (k, v) => `<span><span class="k">${LANDK.lab[k]}</span><span class="v">${stDurS(v)}</span></span>`;
  const bar = l.s === null ? '' : `<div class="pbar">${segs.filter(([a, b]) => b > a).map(([a, b, k]) => `<i style="left:${x(a)}%;width:${((b - a) / len) * 100}%;background:${lkStep(k)[1]}" data-tip="${esc(lkStep(k)[0])} ${stDurS(b - a)}"></i>`).join('')}</div>`;
  const rows = l.phases
    .map((p) => {
      const out = LANDK.states[p.outcome] ? stLandIcon(p.outcome, 's14') : '<span></span>';
      const dur = p.e === null && j.state !== 'running' ? '' : stDurS(end(p) - p.s);
      return `<div class="jph"><span class="sw" style="background:${lkStep(p.k)[1]}"></span><span>${esc(lkStep(p.k)[0])}</span>${out}<span class="mono">${dur}</span></div>${p.parts.map(pnJobPart).join('')}`;
    })
    .join('');
  return `<div class="job"><div class="jh">${stLandIcon(j.state)}<span class="mono">${esc(j.id)}</span><span class="mono sec trunc">${esc(j.repo)} → ${esc(j.target)}</span><span style="flex:1"></span><span class="mono sec">${l.s === null ? '' : pnDT(l.s)}</span></div><div class="jf">${fig('active', l.active)}${fig('gate', l.gate)}${fig('lock', l.lock)}${fig('parked', l.parked)}</div>${bar}${rows}</div>`;
}

const pnJobs = (b) => [...(b.jobs || [])].reverse().map(pnJob).join('') || pnDash;

function pnTaskItem(t) {
  const b = pnBody(t.id);
  const evs = pnEventsOf(t.id);
  const fs = b.findings || [];
  // The body names what a task waits on beyond its own edges; the estate's lists serve until it arrives.
  const depRows = b.dependency_details || t.deps.map((id) => ({ id }));
  const dependentRows = b.dependent_details || t.dependents.map((id) => ({ id }));
  const deps = depRows.map((d) => d.id);
  const dependents = dependentRows.map((d) => d.id);
  const [cur, tabs] = pnTabs([
    ['overview', 'Overview'],
    ['relations', 'Relations', deps.length + dependents.length],
    ['files', 'Files', (t.files || []).length + (b.node?.frontmatter?.attachments || []).length],
    ['checks', 'Checks', (b.verifications || []).length + (b.conditions || []).length],
    ['findings', 'Findings', fs.length],
    ['jobs', 'Jobs', (b.jobs || []).length],
    ['events', 'Events', evs.length],
  ]);
  let c;
  if (cur === 'overview') c = pnSections(b.sections || []) + pnDecisions(b.decisions || []) + pnNotes(b.notes || []);
  else if (cur === 'relations') {
    const group = (title, rows) => `<div class="sect"><h3>${title}<span class="n">${rows.length || ''}</span></h3>${pnRows(rows, (d) => pnRow(d.id, undefined, d.stage === 'merge' ? 'merge' : ''))}</div>`;
    c = group('Depends on', depRows) + group('Unblocks', dependentRows);
  } else if (cur === 'files') c = pnFiles(t);
  else if (cur === 'checks') c = pnChecks(b);
  else if (cur === 'findings') c = pnFindings(b);
  else if (cur === 'jobs') c = pnJobs(b);
  else c = evs.map((e) => pnEventRow(e, false)).join('') || pnDash;
  return `<div class="pstate">${stateChip(nodeState(t))}</div><h2 class="ptitle">${esc(t.title)}</h2>${pnStrip(t)}${pnHeld(t)}${pnInvestigation(t)}${pnDispute(t)}${pnBlockers(t)}${pnWaitCycle(b)}${tabs}${c}`;
}

function pnContainerItem(n) {
  const b = pnBody(n.id);
  const E = store.estate;
  const [done, total] = progress(n);
  const evs = pnEventsOf(n.id);
  const kids = n.children.filter((c) => E.nodes[c]);
  const decs = E.decisions.filter((d) => d.spec === n.id);
  const checks = (b.verifications || []).length + (b.conditions || []).length;
  const [cur, tabs] = pnTabs([
    ['children', kids.some((c) => E.nodes[c].kind === 'plan') ? 'Plans' : 'Tasks', kids.length],
    ['overview', 'Overview'],
    ...(decs.length ? [['decisions', 'Decisions', decs.length]] : []),
    ...(checks ? [['checks', 'Checks', checks]] : []),
    ['jobs', 'Jobs', (b.jobs || []).length],
    ['events', 'Events', evs.length],
  ]);
  let c;
  if (cur === 'children') c = kids.map((x) => pnRow(x, n.id)).join('') || pnDash;
  else if (cur === 'overview') {
    c = (pnSections(b.sections || []) + pnDecisions(b.decisions || []) + pnNotes(b.notes || []) + pnAttachments(n.id)) || pnDash;
  } else if (cur === 'checks') c = pnChecks(b);
  else if (cur === 'jobs') c = pnJobs(b);
  else if (cur === 'decisions') c = decs.map((d) => pnRow(d.id)).join('');
  else c = evs.map((e) => pnEventRow(e, true)).join('') || pnDash;
  return `<div class="pstate">${stateChip(nodeState(n))}</div><h2 class="ptitle">${esc(n.title)}</h2><div class="facts"><span class="k">Progress</span><span class="v">${pnSegbar(total ? done / total : 0)}<span class="mono sec">${done}/${total}</span></span><span class="k">Waves</span><span class="v">${pnWspan(span(n))}</span></div>${pnInvestigation(n)}${pnDispute(n)}${pnResync(n)}${pnBlockers(n)}${tabs}${c}`;
}

function pnEventItem(e) {
  const E = store.estate;
  const r = e.run ? E_RUN(e.run) : null;
  const dur = r && r.end && r.end_ev === e.id ? pnDur(Date.parse(r.end) - Date.parse(r.start)) : '';
  const [cur, tabs] = pnTabs([['overview', 'Overview'], ['raw', 'Raw']]);
  const facts = [
    ['Time', `<span class="mono">${pnDT(Date.parse(e.t))}</span>`],
    ['Actor', `<span class="mono trunc">${esc(e.actor)}</span>`],
    r ? ['Run', `${runChip(r)}${waveLabel([r.wave])}`] : null,
    dur ? ['Duration', `<span class="mono">${dur}</span>`] : null,
    ['Command', `<span class="mono">${esc(e.cmd)}</span>`],
  ].filter(Boolean);
  const body = e.body.filter(Boolean);
  const c = cur === 'raw'
    ? `<div class="rawbar"><button class="btn sm" data-act="copy" data-v="${esc(e.raw)}">${I('copy', 's14')}Copy</button></div><pre class="raw">${esc(e.raw)}</pre>`
    : (body.length ? `<div class="sect">${md(body.map((x) => (body.length > 1 ? `- ${x}` : x)).join('\n'))}</div>` : '') +
      (e.node && (E.nodes[e.node] || E.decisions.some((d) => d.id === e.node)) ? `<div class="sect"><h3>Node</h3>${pnRow(e.node)}</div>` : '');
  return `<h2 class="ptitle ev">${SI(e.state, 's20')}${esc(e.title)}</h2><div class="facts">${facts.map(([k, v]) => `<span class="k">${k}</span><span class="v">${v}</span>`).join('')}</div>${tabs}${c}`;
}

const PANEL_ITEMS = { task: pnTaskItem, plan: pnContainerItem, spec: pnContainerItem, event: pnEventItem };

const pnCrumb = (id, label) => `<button class="mono" data-act="open" data-id="${esc(id)}">${esc(label)}</button>`;
const PN_SEP = () => I('chevron-right', 's12');

function pnCrumbs(id, kind, subject) {
  if (kind === 'event') {
    const chain = subject && store.estate.nodes[subject.node] ? [...ancestors(subject.node), subject.node] : [];
    return chain.map((c, i) => pnCrumb(c, rel(c, chain[i - 1]))).concat(`<span class="cur mono">${esc(id)}</span>`).join(PN_SEP());
  }
  if (kind === 'decision') {
    const spec = subject?.spec && store.estate.nodes[subject.spec] ? pnCrumb(subject.spec, subject.spec) + PN_SEP() : '';
    return `${spec}<span class="cur mono trunc">${esc(subject?.slug || id)}</span>`;
  }
  const chain = [...ancestors(id), id];
  return chain
    .map((c, i) => (i === chain.length - 1 ? `<span class="cur mono trunc">${esc(rel(c, chain[i - 1]))}</span>` : pnCrumb(c, rel(c, chain[i - 1]))))
    .join(PN_SEP());
}

function pnKind(id) {
  const E = store.estate;
  if (E.nodes[id]) return E.nodes[id].kind;
  return E.decisions.some((d) => d.id === id) ? 'decision' : 'event';
}

// `undefined` while the event is still being fetched, `null` once the server has none.
function pnEvent(id) {
  if (id in PN.events) return PN.events[id];
  const loaded = Object.values(store.windows).flatMap((w) => w.events).find((e) => e.id === id);
  if (loaded) return (PN.events[id] = loaded);
  if (!PN.asked.has(id)) {
    PN.asked.add(id);
    store.event(id).then((e) => {
      PN.events[id] = e;
      if (route.item === id) renderPanel();
    });
  }
  return undefined;
}

function pnShell(panel) {
  if (PN.ready) return;
  PN.ready = true;
  panel.setAttribute('tabindex', '-1');
  panel.setAttribute('role', 'dialog');
  panel.innerHTML = '<div id="pgrab" role="separator" aria-orientation="vertical" aria-label="Resize" tabindex="0"></div><div id="phead"></div><div id="pbody"></div>';
  const scrim = document.createElement('div');
  scrim.id = 'scrim';
  document.body.appendChild(scrim);

  const width = (px) => {
    document.documentElement.style.setProperty('--pw', `${clamp(px, 420, window.innerWidth * 0.8)}px`);
    window.dispatchEvent(new Event('panelwidth'));
  };
  const grab = panel.querySelector('#pgrab');
  grab.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    grab.classList.add('drag');
    const move = (ev) => width(ev.clientX);
    const up = () => {
      grab.classList.remove('drag');
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  });
  grab.addEventListener('keydown', (e) => {
    const step = e.key === 'ArrowRight' ? 24 : e.key === 'ArrowLeft' ? -24 : 0;
    if (!step) return;
    e.preventDefault();
    width(panel.getBoundingClientRect().width + step);
  });
}

function pnFocusKey(panel) {
  const el = panel.contains(document.activeElement) ? document.activeElement.closest('[data-act]') : null;
  return el ? { act: el.dataset.act, id: el.dataset.id, k: el.dataset.k } : null;
}

function renderPanel() {
  const E = store.estate;
  const id = route.item;
  const panel = document.getElementById('panel');
  document.body.classList.toggle('docked', !!id);
  pnShell(panel);
  if (!id) {
    if (PN.item === null) return;
    PN.item = null;
    panel.querySelector('#phead').innerHTML = panel.querySelector('#pbody').innerHTML = '';
    const back = PN.opener;
    PN.opener = null;
    if (back?.isConnected) back.focus();
    else document.body.focus();
    return;
  }

  const opening = PN.item === null;
  const kind = pnKind(id);
  if (id !== PN.item) {
    if (opening && !panel.contains(document.activeElement)) PN.opener = document.activeElement;
    PN.item = id;
    if (kind !== 'event' && kind !== 'decision') {
      store.watch([id]);
      store.setWindow('item', { node: id, subtree: kind !== 'task' });
    }
  }
  const keep = pnFocusKey(panel);
  const head = panel.querySelector('#phead');
  const body = panel.querySelector('#pbody');
  const scroll = body.scrollTop;
  const sameItem = body.dataset.item === id;
  const subject = kind === 'event' ? pnEvent(id) : kind === 'decision' ? E.decisions.find((d) => d.id === id) : E.nodes[id];

  panel.setAttribute('aria-label', id);
  head.innerHTML = `<div class="crumbs">${pnCrumbs(id, kind, subject)}</div><button class="iconbtn" data-act="copy" data-v="${esc(id)}" aria-label="Copy id">${I('copy')}</button><button class="iconbtn" data-act="close" aria-label="Close">${I('x')}</button>`;
  const draw = PANEL_ITEMS[kind];
  body.innerHTML = `<div class="pin">${subject && draw ? draw(subject) : ''}</div>`;
  body.dataset.item = id;
  body.scrollTop = sameItem ? scroll : 0;

  const back = keep && panel.querySelector(`[data-act="${keep.act}"]${keep.id ? `[data-id="${CSS.escape(keep.id)}"]` : ''}${keep.k ? `[data-k="${CSS.escape(keep.k)}"]` : ''}`);
  if (back) back.focus();
  else if (opening || keep) panel.focus();
}

// execCommand is the fallback because navigator.clipboard exists only in a secure context and tm web is served over plain http.
async function copyText(value) {
  if (window.isSecureContext && navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {}
  }
  const from = document.activeElement;
  const area = document.createElement('textarea');
  try {
    area.value = value;
    area.setAttribute('readonly', '');
    area.style.cssText = 'position:fixed;top:0;left:0;opacity:0';
    document.body.appendChild(area);
    area.select();
    return document.execCommand('copy') === true;
  } catch {
    return false;
  } finally {
    area.remove();
    from?.focus?.();
  }
}

document.addEventListener('click', (e) => {
  const el = e.target.closest?.('#panel [data-act]');
  if (!el) return;
  const { act, id, k, v } = el.dataset;
  const E = store.estate;
  if (act === 'open') go({ item: id, tab: E.nodes[id] && E.nodes[id].kind === E.nodes[route.item]?.kind ? route.tab : null });
  else if (act === 'close') go({ item: null, tab: null });
  else if (act === 'tab') go({ tab: k });
  else if (act === 'copy') {
    el.focus();
    copyText(v).then((ok) => refusalToast(ok ? 'Copied' : 'Copy failed'));
  } else if (act === 'takeback') store.takeBack(id);
  else return;
  e.preventDefault();
});

// Capture phase: the kit's own Escape handler closes a popover or tip first, and that Escape is theirs; the settings modal's Escape is its own too.
document.addEventListener(
  'keydown',
  (e) => {
    if (e.key === 'Escape' && route.item && !route.settings && !POP.el && !TIP.pinned) go({ item: null, tab: null });
  },
  true,
);

const PN_CSS = `
.iconbtn{display:inline-grid;place-items:center;width:28px;height:28px;border-radius:6px;color:var(--sec);flex:none}
.iconbtn:hover{background:var(--rule);color:var(--text)}
.iconbtn.bd:not(.on){background:var(--bg)}
.rounds{font:500 11px JBM,monospace;color:var(--sec)}
.tag{display:inline-flex;align-items:center;height:20px;padding:0 6px;border-radius:4px;background:var(--rule);color:var(--sec);font-size:11px;font-weight:500}
.btn.heldb{background:var(--held);border-color:var(--held);color:var(--bg)}
.segs{display:flex;gap:2px}
.segs i{display:block;width:4px;height:10px;border-radius:1px;background:var(--rule)}
.segs i.g{background:var(--done)}
#panel{position:fixed;top:var(--top);left:0;bottom:0;width:var(--pw);max-width:100vw;background:var(--bg);border-right:1px solid var(--border);z-index:20;display:none;flex-direction:column}
#panel:focus{outline:none}
body.docked #panel{display:flex}
#scrim{position:fixed;top:var(--top);left:0;right:0;bottom:0;background:rgba(15,20,25,.34);z-index:15;display:none;pointer-events:none}
body.docked #scrim{display:block}
#pgrab{position:absolute;right:-4px;top:0;bottom:0;width:8px;cursor:col-resize;z-index:2}
#pgrab:hover,#pgrab.drag,#pgrab:focus-visible{background:linear-gradient(90deg,transparent 3px,var(--blue) 3px,var(--blue) 5px,transparent 5px)}
#phead{display:flex;align-items:center;gap:4px;height:44px;padding:0 12px 0 20px;border-bottom:1px solid var(--rule);flex:none}
.crumbs{flex:1;display:flex;align-items:center;gap:2px;min-width:0;color:var(--sec)}
.crumbs button{color:var(--sec);padding:2px 4px;border-radius:4px;white-space:nowrap}.crumbs button:hover{color:var(--blue);background:var(--sel)}
.crumbs .cur{color:var(--text);padding:2px 4px}
#pbody{flex:1;overflow:auto}
.pin{padding:20px 24px 40px}
.ptitle{font-size:18px;font-weight:600;line-height:1.35;margin:0 0 16px}
.ptitle.ev{display:flex;gap:8px;align-items:center}
.strip{display:grid;border:1px solid var(--border);border-radius:8px;overflow-x:auto}
.cell{padding:10px 10px 9px;display:flex;flex-direction:column;gap:6px;min-width:0}
.cell+.cell{border-left:1px solid var(--rule)}
.cell .c1{display:flex;align-items:center;gap:6px;font-weight:500;min-width:0;white-space:nowrap}
.cell .c2{display:flex;align-items:center;gap:6px;min-height:20px;width:0;min-width:100%}
.cell .c1 .wv{margin-left:auto;font-weight:400;flex:none}
.cell.cur{background:var(--sel)}
.facts{display:grid;grid-template-columns:72px minmax(0,1fr) 72px minmax(0,1fr);gap:8px 12px;align-items:center;margin-top:14px}
.facts .k{color:var(--sec)}
.facts .v{display:flex;gap:6px;flex-wrap:wrap;min-width:0;align-items:center}
.tabs{display:flex;gap:4px;border-bottom:1px solid var(--border);margin:20px 0 16px}
.tabs button{height:36px;padding:0 10px;color:var(--sec);font-weight:500;border-bottom:2px solid transparent;margin-bottom:-1px;display:flex;align-items:center;gap:6px}
.tabs button:hover{color:var(--text)}
.tabs button.on{color:var(--text);border-color:var(--text)}
.tabs .n{font:500 11px JBM,monospace;color:var(--sec)}
.sect{margin-bottom:20px}
.strip+.sect,.facts+.sect{margin-top:16px;margin-bottom:0}
.sect h3{font-size:12px;font-weight:500;color:var(--sec);margin:0 0 8px;display:flex;gap:8px;align-items:center}
.sect h3 .n{font:500 11px JBM,monospace}
.rrow{display:grid;grid-template-columns:16px minmax(0,max-content) minmax(0,1fr) auto;align-items:center;gap:10px;height:36px;border-bottom:1px solid var(--rule);cursor:pointer;padding:0 4px;width:100%}
.rrow:hover{background:var(--alt)}
.rrow .id{max-width:260px}
.frow{display:flex;align-items:center;gap:8px;height:28px;min-width:0}
.frow.dir{color:var(--sec);margin-top:6px}
.frow.file{padding-left:24px}
.frow.scope{padding-left:48px}
.crow{display:grid;grid-template-columns:16px minmax(0,1fr) auto;gap:10px;align-items:center;min-height:36px;border-bottom:1px solid var(--rule);padding:6px 0}
.crow .ans{margin-top:6px;padding-left:10px;border-left:2px solid var(--rule)}
.erow{display:grid;grid-template-columns:44px 16px minmax(0,max-content) minmax(0,1fr) auto;gap:10px;align-items:center;height:32px;border-bottom:1px solid var(--rule);cursor:pointer;padding:0 4px;width:100%}
.erow.noid{grid-template-columns:96px 16px minmax(0,1fr) auto}
.erow>span:first-child{white-space:nowrap}
.erow:hover{background:var(--alt)}
.erow.sel{background:var(--sel)}
.erow .id{max-width:170px}
.job{border:1px solid var(--border);border-radius:8px;padding:12px 14px;margin-bottom:12px}
.job .jh{display:flex;align-items:center;gap:8px;min-width:0}
.job .jf{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:4px 12px;margin:10px 0}
.job .jf>span{display:flex;flex-direction:column;gap:1px;min-width:0}
.job .jf .k{color:var(--sec);font-size:12px}.job .jf .v{font:500 12px JBM,monospace;min-height:17px}
.pbar{position:relative;height:12px;border-radius:3px;background:var(--rule);overflow:hidden;margin-bottom:10px}
.pbar i{position:absolute;top:0;bottom:0;display:block;min-width:2px}
.jph{display:grid;grid-template-columns:10px minmax(0,1fr) auto 64px;gap:8px;align-items:center;height:28px;border-top:1px solid var(--rule)}
.jph .sw{width:10px;height:10px;border-radius:2px}
.jpt{display:grid;grid-template-columns:16px minmax(0,1fr) auto 64px;gap:8px;align-items:center;height:26px;padding-left:18px;color:var(--sec)}
.jph .mono:last-child,.jpt .mono:last-child{text-align:right}
.rawbar{display:flex;justify-content:flex-end;margin-bottom:6px}
pre.raw{font:12px/1.5 JBM,monospace;background:var(--alt);border:1px solid var(--rule);border-radius:6px;padding:12px;overflow:auto;margin:0}
`;

if (document.head) {
  const style = document.createElement('style');
  style.id = 'panel-css';
  style.textContent = PN_CSS;
  document.head.appendChild(style);
}
