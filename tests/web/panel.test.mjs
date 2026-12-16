import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';
import fs from 'node:fs';

const ROOT = fileURLToPath(new URL('../..', import.meta.url));
const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;

async function open(variant, item, { tab, view = 'now', width = 1440 } = {}) {
  const query = [item && `item=${item}`, tab && `tab=${tab}`].filter(Boolean).join('&');
  const page = await openPage({ variant, path: `/#/${view}${query ? `?${query}` : ''}`, width });
  return page;
}

// `data` is the seeded document with the parts the fixture leaves empty filled in by hand.
async function openData(data, item, { tab, width = 1440 } = {}) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  const query = [`item=${item}`, tab && `tab=${tab}`].filter(Boolean).join('&');
  return openPage({ html: page, path: `/#/now?${query}`, width });
}

// The landed task of the full fixture, with every tab filled.
function filled() {
  const d = structuredClone(seeded('full'));
  const id = 'S1-P1-landed';
  const b = d.bodies[id];
  b.sections = [
    ...b.sections,
    { key: 'zeta', header: '## Zeta', content: 'Zeta text.', ordinal: 2 },
    { key: 'acceptance', header: '## Acceptance', content: 'Acceptance text.', ordinal: 3 },
    { key: 'objective', header: '## Objective', content: 'Objective text.', ordinal: 4 },
    { key: 'context', header: '## Context', content: 'Context text.', ordinal: 5 },
  ];
  b.verifications = [{ id: 1, verification_type: 'test_command', target_path: 'pytest -q', expected_pattern: null, last: { passed: true, timed_out: false, commit_sha: 'a1b2c3d4e5f6', on_own_branch: true, ran_at: '2026-11-28T19:25:01+00:00', ran_by: 'cli' } }];
  b.conditions = [{ idx: 1, needs: 'the freeze lifts', command: 'true', stage: 'claim', last_result: 0 }];
  b.decisions = [{ id: 'decision-D1', question: 'Ship the wave?', option: 'go', label: 'Go now', note: 'Ship it after the freeze.', stage: 'claim' }];
  b.lease = { agent_id: 'agent-lease', last_heartbeat: '2026-11-28T19:25:01+00:00' };
  b.dependency_details = [{ id: 'S1-P1-blocked', title: 'x', kind: 'task', status: 'READY', finished: false, inherited_from: 'S1-P1' }];
  b.dependent_details = [{ id: 'S1-P1-ready', title: 'x', kind: 'task', status: 'READY', finished: false }, { id: 'S1-P1-reviewing', title: 'y', kind: 'task', status: 'REVIEWING', finished: false }];
  b.node.frontmatter = { attachments: [{ asset: 'a.txt', name: 'figures.txt', caption: 'Figures', mime: 'text/plain', source: { uri: 'f', state: 'fresh' }, size_bytes: 1 }] };
  d.estate.nodes[id].files = [['src/pkg/new.py', true, [['', 'exclusive']]], ['README.md', false, [['', 'shared']]]];
  for (const c of ['S1', 'S1-P1']) {
    d.bodies[c].sections = [{ key: 'objective', header: '## Objective', content: `${c} objective.`, ordinal: 1 }, { key: 'extra', header: '## Extra', content: `${c} extra.`, ordinal: 2 }];
    d.bodies[c].conditions = [{ idx: 1, needs: `${c} waits`, command: 'false', stage: 'claim', last_result: null }];
    d.bodies[c].verifications = [{ id: 1, verification_type: 'test_command', target_path: `${c} gate`, expected_pattern: null, last: { passed: true, timed_out: false, commit_sha: 'a1b2c3d4e5f6', on_own_branch: true, ran_at: '2026-11-28T19:25:01+00:00', ran_by: 'cli' } }];
    d.bodies[c].decisions = [{ id: `decision-${c}`, question: `${c} ready?`, option: 'go', label: 'Go now', note: `${c} owner note`, stage: 'claim' }];
    d.bodies[c].notes = [`${c} note`];
    d.bodies[c].node.frontmatter = { attachments: [{ asset: 'b.txt', name: `${c}.txt`, caption: '', mime: 'text/plain', source: { uri: 'f', state: 'fresh' }, size_bytes: 1 }] };
  }
  return d;
}

const text = (page, sel) => page.eval(`${q(sel)}?.textContent ?? null`);
const texts = (page, sel) => page.eval(`[...document.querySelectorAll(${JSON.stringify(sel)})].map((e) => e.textContent.trim())`);
const route = (page) => page.eval('JSON.stringify(route)').then(JSON.parse);

test('the panel and its backdrop cover Now and Specs, and the backdrop, Escape and the close button each close it', async () => {
  for (const view of ['now', 'specs']) {
    const page = await open('full', 'S1-P1-ready', { view });
    try {
      for (const how of ['backdrop', 'escape', 'close']) {
        if (how !== 'backdrop') await page.eval("go({ item: 'S1-P1-ready' })");
        assert.equal(await page.eval(`getComputedStyle(${q('#scrim')}).display`), 'block', `${view} backdrop`);
        assert.notEqual(await page.eval(`getComputedStyle(${q('#scrim')}).backgroundColor`), 'rgba(0, 0, 0, 0)');
        assert.equal(await page.eval(`getComputedStyle(${q('#panel')}).display`), 'flex');
        if (how === 'backdrop') await page.eval(`${q('#scrim')}.click()`);
        else if (how === 'escape') await page.key('Escape');
        else await page.click('#panel [data-act="close"]');
        assert.equal((await route(page)).item, undefined, `${view} ${how}`);
        assert.equal(await page.eval(`getComputedStyle(${q('#scrim')}).display`), 'none');
        assert.equal(await page.eval(`getComputedStyle(${q('#panel')}).display`), 'none');
      }
    } finally {
      await page.close();
    }
  }
});

test('a store update draws the open panel once', async () => {
  const page = await open('full', 'S1-P1-ready');
  try {
    const drawn = (run) => page.eval(`(async () => {
      let n = 0;
      const seen = new MutationObserver((records) => { n += records.filter((r) => r.target.id === 'pbody' && r.addedNodes.length).length; });
      seen.observe(${q('#panel')}, { childList: true, subtree: true });
      await ${run};
      await new Promise((r) => setTimeout(r, 50));
      seen.disconnect();
      return n;
    })()`);
    const once = await drawn('renderPanel()');
    assert.ok(once >= 1);
    assert.equal(await drawn("store.setWindow('timeline', {})"), once);
  } finally {
    await page.close();
  }
});

test('changing view closes the panel', async () => {
  const page = await open('full', 'S1-P1-ready');
  try {
    await page.eval("go({ view: 'specs' })");
    assert.equal((await route(page)).item, undefined);
    assert.equal(await page.eval(`getComputedStyle(${q('#panel')}).display`), 'none');
  } finally {
    await page.close();
  }
});

test('breadcrumbs are buttons that open each ancestor, and the panel has no full-page control', async () => {
  const page = await open('full', 'S1-P1-ready', { tab: 'files' });
  try {
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('#phead .crumbs button')].map((b) => [b.tagName, b.dataset.act, b.dataset.id])`), [
      ['BUTTON', 'open', 'S1'],
      ['BUTTON', 'open', 'S1-P1'],
    ]);
    assert.deepEqual(await texts(page, '#phead .crumbs .cur'), ['ready']);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('#phead button')].map((b) => b.dataset.act).filter((a) => a !== 'open')`), ['copy', 'close']);
    await page.click('#phead .crumbs button[data-id="S1-P1"]');
    assert.deepEqual(await route(page), { view: 'now', item: 'S1-P1' });
    assert.match(await text(page, '#pbody .ptitle'), /\S/);
    assert.equal(await page.eval(`document.querySelectorAll('.tabs button').length`), 4);
  } finally {
    await page.close();
  }
});

test('dragging the edge resizes the panel between 420 px and 80 % of the viewport', async () => {
  const page = await open('full', 'S1-P1-ready');
  try {
    const drag = async (x) => {
      await page.eval(`(() => {
        const g = document.getElementById('pgrab');
        g.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, clientX: 800 }));
        window.dispatchEvent(new PointerEvent('pointermove', { clientX: ${x} }));
        window.dispatchEvent(new PointerEvent('pointerup', { clientX: ${x} }));
      })()`);
      return page.eval(`document.getElementById('panel').getBoundingClientRect().width`);
    };
    assert.equal(await page.eval(`document.getElementById('panel').getBoundingClientRect().width`), 640);
    assert.equal(await drag(100), 1152);
    assert.equal(await drag(1300), 420);
    assert.equal(await drag(740), 700);
    await page.eval(`window.dispatchEvent(new PointerEvent('pointermove', { clientX: 0 }))`);
    assert.equal(await page.eval(`document.getElementById('panel').getBoundingClientRect().width`), 700, 'a move after the drag ended resizes nothing');
  } finally {
    await page.close();
  }
});

test('a task strip shows only the steps it has, with the wave label in the top row and no step name truncated at 640 px', async () => {
  const page = await open('full', 'S1-P1-fixing');
  try {
    assert.deepEqual(await texts(page, '.strip .cell .c1 .nm'), ['Implement', 'Review', 'Fix', 'Merge', 'Merge']);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('.strip .cell')].map((c) => !!c.querySelector('.c1 > .wv'))`), [true, true, true, true, true]);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('.strip .cell')].map((c) => c.querySelector('.c2 .wv'))`), [null, null, null, null, null]);
    const widths = await page.eval(`[...document.querySelectorAll('.strip .c1 .nm')].map((n) => [n.scrollWidth, n.clientWidth])`);
    for (const [scroll, client] of widths) assert.ok(scroll > 0 && scroll <= client, `${scroll} <= ${client}`);
    assert.equal(await page.eval(`document.getElementById('panel').getBoundingClientRect().width`), 640);
    assert.ok(await page.eval(`${q('.strip')}.scrollWidth <= ${q('.strip')}.clientWidth`), 'every cell fits at the default width');
    const wave = await page.eval(`(() => { const c = document.querySelector('.strip .cell .c1'); const w = c.querySelector('.wv').getBoundingClientRect(); return [w.right, c.getBoundingClientRect().right]; })()`);
    assert.ok(wave[1] - wave[0] < 2, 'the wave label is right-aligned in the top row');
    assert.deepEqual(await texts(page, '.strip .cell.cur .c1 .nm'), ['Fix']);
    assert.equal(await text(page, '.strip .cell:nth-child(2) .c2 .st-findings'), '1', 'the review cell holds the open-findings count');
    assert.match(await text(page, '.strip .cell:nth-child(2) .c2 .run'), /claude/);
  } finally {
    await page.close();
  }
});

test('the lease shows on the current cell, on hover and on focus', async () => {
  const page = await open('full', 'S1-P1-fixing');
  try {
    const tip = () => page.eval(`(() => { const t = document.getElementById('tip'); return t && t.style.display === 'block' ? t.textContent : null; })()`);
    await page.eval(`${q('.strip .cell.cur')}.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))`);
    assert.match(await tip(), /^held by agent-f\nlast heartbeat \d\d:\d\d\nclaim ready \d\d:\d\d$/);
    await page.eval(`document.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))`);
    assert.equal(await tip(), null);
    assert.equal(await page.eval(`${q('.strip .cell.cur')}.tabIndex`), 0, 'the cell takes keyboard focus');
    await page.eval(`${q('.strip .cell.cur')}.dispatchEvent(new FocusEvent('focusin', { bubbles: true }))`);
    assert.match(await tip(), /^held by agent-f/);
  } finally {
    await page.close();
  }
});

test('the Merge cell draws the record the landing runner wrote: its start, end, times and phases', async () => {
  const d = structuredClone(seeded('full'));
  const job = d.bodies['S1-P1-landed'].jobs.at(-1);
  const stamp = (iso) => {
    const at = new Date(iso);
    const mon = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][at.getMonth()];
    return `${mon} ${at.getDate()} ${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`;
  };
  const tip = (page) => page.eval(`(() => { const t = document.getElementById('tip'); return t && t.style.display === 'block' ? t.textContent : null; })()`);
  const focus = (page) => page.eval(`[...document.querySelectorAll('.strip .cell')].find((c) => c.textContent.includes('Merge')).dispatchEvent(new FocusEvent('focusin', { bubbles: true }))`);
  assert.ok(job.phases.length > 0 && job.started_at && job.ended_at, 'the seeded landing holds the runner\'s record');
  const page = await openData(d, 'S1-P1-landed');
  try {
    await focus(page);
    const phases = job.phases.map((p) => `\n${p.step} 0s ${p.outcome.replace(/_/g, ' ')}`).join('');
    assert.equal(await tip(page), `merge succeeded\nstep merge\nstarted ${stamp(job.started_at)}\nended ${stamp(job.ended_at)}\nactive 0s\nparked 0s\nlock 0s${phases}`);
  } finally {
    await page.close();
  }

  const times = { ...job, phases: [], started_at: null, ended_at: null };
  d.bodies['S1-P1-landed'].jobs[d.bodies['S1-P1-landed'].jobs.length - 1] = times;
  const bare = await openData(d, 'S1-P1-landed');
  try {
    await focus(bare);
    assert.equal(await tip(bare), 'merge succeeded\nstep merge');
  } finally {
    await bare.close();
  }
});

test('the current cell and the lease chip draw a lease holding only agent_id and last_heartbeat', async () => {
  const d = structuredClone(seeded('full'));
  d.bodies['S1-P1-fixing'].lease = { agent_id: 'agent-only', last_heartbeat: '2026-11-28T19:25:01+00:00' };
  const page = await openData(d, 'S1-P1-fixing');
  try {
    await page.eval(`${q('.strip .cell.cur')}.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))`);
    const tip = await page.eval(`document.getElementById('tip').textContent`);
    assert.match(tip, /^held by agent-only\nlast heartbeat \d\d:\d\d$/);
    assert.deepEqual(await texts(page, '.facts .v .chip'), ['agent-only']);
  } finally {
    await page.close();
  }
});

test('the current cell says whether the lease\'s claim has finished', async () => {
  const d = structuredClone(seeded('full'));
  const lease = (extra) => ({ agent_id: 'agent-c', last_heartbeat: '2026-11-28T19:25:01+00:00', ...extra });
  d.bodies['S1-P1-fixing'].lease = lease({ claim_ready_at: null });
  const page = await openData(d, 'S1-P1-fixing');
  try {
    await page.eval(`${q('.strip .cell.cur')}.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))`);
    assert.match(await page.eval(`document.getElementById('tip').textContent`), /^held by agent-c\nlast heartbeat \d\d:\d\d\nclaim running$/);
  } finally {
    await page.close();
  }
});

test('Held by shows only when something holds the task, and Take back calls store.takeBack', async () => {
  const page = await open('full', 'S1-P1-ready');
  try {
    assert.equal(await page.eval(`document.querySelector('.facts')`), null);
    await page.eval(`go({ item: 'S1-P1-held' })`);
    assert.deepEqual(await texts(page, '.facts .k'), ['Held by']);
    assert.match(await text(page, '.facts .v .chip'), /agent-held/);
    await page.eval(`globalThis.taken = []; store.takeBack = (id) => { taken.push(id); return Promise.resolve(true); }`);
    await page.click('[data-act="takeback"]');
    assert.deepEqual(await page.eval('taken'), ['S1-P1-held']);
    await page.eval(`go({ item: 'S1-P1-waiting' })`);
    assert.match(await text(page, '.facts .v'), /keep/, 'an open decision holds a task too');
    assert.equal(await page.eval(`document.querySelector('[data-act="takeback"]')`), null);
  } finally {
    await page.close();
  }
});

test('a task with every tab filled draws Overview, Relations, Files, Checks, Findings and Events', async () => {
  const data = filled();
  const page = await openData(data, 'S1-P1-landed');
  try {
    assert.deepEqual(await texts(page, '.tabs button'), ['Overview', 'Relations3', 'Files3', 'Checks2', 'Findings1', 'Jobs1', 'Events13']);
    assert.deepEqual(await texts(page, '#pbody .sect h3'), ['Objective', 'Acceptance', 'Context', 'Merge', 'Zeta', 'Decisions1', 'Notes1']);
    assert.deepEqual(await texts(page, '#pbody .mdx'), ['Objective text.', 'Acceptance text.', 'Context text.', data.bodies['S1-P1-landed'].sections[0].content, 'Zeta text.', 'Ship it after the freeze.', 'Totals sum the rows the sources report.']);
    assert.deepEqual(await texts(page, '#pbody .crow .mono'), ['decision-D1', '1']);

    await page.click('[data-k="relations"]');
    assert.deepEqual(await texts(page, '#pbody .sect h3'), ['Depends on1', 'Unblocks2']);
    assert.deepEqual(await texts(page, '#pbody .rrow .id'), ['S1-P1-blocked', 'S1-P1-ready', 'S1-P1-reviewing']);

    await page.click('[data-k="files"]');
    assert.deepEqual(await texts(page, '#pbody .frow .mono'), ['core', 'tm/S1-P1-landed', '1', '1', 'src/pkg/', 'new.py', './', 'README.md']);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('#pbody .frow.file .ic')].map((e) => e.dataset.tip)`), ['new', 'exclusive', 'changed', 'shared']);
    assert.deepEqual(await texts(page, '#pbody .sect h3'), ['Attachments1']);

    await page.click('[data-k="checks"]');
    assert.deepEqual((await texts(page, '#pbody .sect h3')).map((t) => t.replace(/ [A-Z][a-z]{2} \d+ \d\d:\d\d$/, '')), ['Verifications', 'Conditions1']);
    assert.deepEqual(await texts(page, '#pbody .crow .mono'), ['pytest -q', 'a1b2c3d', 'true']);

    await page.click('[data-k="findings"]');
    assert.match(await text(page, '#pbody .sect h3'), /^Review round 1/);
    assert.match(await text(page, '#pbody .crow'), /The total drops the sources whose date did not change\./);
    assert.match(await text(page, '#pbody .ans'), /^Answer [0-9a-f]{40}$/);

    await page.click('[data-k="events"]');
    await waitFor(() => page.eval(`document.querySelectorAll('#pbody .erow').length > 0`), 'the item window');
    const rows = await page.eval(`[...document.querySelectorAll('#pbody .erow')].map((r) => [r.classList.contains('noid'), r.querySelector('.id'), r.dataset.id])`);
    const mine = data.events.events.filter((e) => e.node === 'S1-P1-landed').map((e) => e.id);
    assert.deepEqual(rows.map((r) => r[2]), mine);
    assert.ok(rows.every((r) => r[0] && r[1] === null), 'one row per event, without the node id');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('?tab= selects a tab and survives a reload', async () => {
  const page = await open('full', 'S1-P1-landed', { tab: 'findings' });
  try {
    assert.deepEqual(await texts(page, '.tabs button.on'), ['Findings1']);
    // The old document stays complete with its tab on until the reload replaces it; the marker
    // tells the two documents apart.
    await page.eval('window.beforeReload = true; location.reload()');
    await waitFor(() => page.eval(`!window.beforeReload && document.readyState === 'complete' && !!document.querySelector('.tabs button.on')`).catch(() => false), 'the reload');
    assert.deepEqual(await texts(page, '.tabs button.on'), ['Findings1']);
  } finally {
    await page.close();
  }
});

test('empty tabs draw a dash and no rows', async () => {
  const data = structuredClone(seeded('full'));
  data.events.events = data.events.events.filter((e) => e.node !== 'S1-P1-blocked');
  data.bodies['S1-P1-blocked'].verifications = [];
  const page = await openData(data, 'S1-P1-blocked', { tab: 'findings' });
  try {
    for (const tab of ['findings', 'events']) {
      await page.click(`[data-k="${tab}"]`);
      assert.equal(await page.eval(`document.querySelectorAll('#pbody .crow, #pbody .erow, #pbody .sect').length`), 0, tab);
      assert.equal(await text(page, '.pin > .sec'), '—', tab);
    }
    await page.click('[data-k="checks"]');
    assert.deepEqual(await texts(page, '#pbody .sect h3'), ['Verifications', 'Conditions1']);
    assert.equal(await text(page, '#pbody .sect > .sec'), '—');
  } finally {
    await page.close();
  }
});

test('a spec and a plan show every section, decisions, notes and attachments in Overview and their verifications and conditions in Checks', async () => {
  const page = await openData(filled(), 'S1');
  try {
    assert.deepEqual((await texts(page, '.tabs button')).slice(0, 3), ['Plans3', 'Overview', 'Decisions2']);
    await page.click('[data-k="overview"]');
    assert.deepEqual(await texts(page, '#pbody .sect h3'), ['Objective', 'Extra', 'Decisions1', 'Notes1', 'Attachments1']);
    await page.click('[data-k="checks"]');
    assert.deepEqual((await texts(page, '#pbody .sect h3')).map((t) => t.replace(/ [A-Z][a-z]{2} \d+ \d\d:\d\d$/, '')), ['Verifications', 'Conditions1']);
    assert.deepEqual(await texts(page, '#pbody .crow .mono'), ['S1 gate', 'a1b2c3d', 'false']);
    await page.click('[data-k="events"]');
    assert.equal(await page.eval(`document.querySelectorAll('#pbody .erow:not(.noid) .id').length > 0`), true, 'a container lists its subtree with node ids');
    await page.eval(`go({ item: 'S1-P1', tab: 'overview' })`);
    assert.deepEqual(await texts(page, '#pbody .sect h3'), ['Objective', 'Extra', 'Decisions1', 'Notes1', 'Attachments1']);
    assert.deepEqual(await texts(page, '.facts .k'), ['Progress', 'Waves']);
  } finally {
    await page.close();
  }
});

test('an event item shows its facts, its body and its node, and a Raw tab with the ledger row', async () => {
  const data = seeded('full');
  const ev = data.events.events.find((e) => e.cmd === 'finding add');
  const page = await open('full', ev.id);
  try {
    assert.deepEqual(await texts(page, '.facts .k'), ['Time', 'Actor', 'Run', 'Command']);
    assert.equal(await text(page, '.ptitle'), ev.title);
    assert.match(await text(page, '#pbody .mdx'), /The total drops|The report omits/);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('#phead .crumbs button')].map((b) => b.dataset.id)`), ['S1', 'S1-P1', ev.node]);
    assert.equal(await text(page, '#phead .crumbs .cur'), ev.id);
    assert.deepEqual(await texts(page, '#pbody .sect h3'), ['Node']);
    await page.click('#pbody .rrow');
    assert.equal((await route(page)).item, ev.node);
    await page.eval(`go({ item: ${JSON.stringify(ev.id)}, tab: 'raw' })`);
    assert.equal(await text(page, 'pre.raw'), ev.raw);
    await page.eval(`globalThis.copied = []; navigator.clipboard.writeText = (t) => { copied.push(t); return Promise.resolve(); }`);
    await page.click('#pbody [data-act="copy"]');
    assert.deepEqual(await page.eval('copied'), [ev.raw]);
  } finally {
    await page.close();
  }
});

test('an event with a run shows the run and its duration', async () => {
  const data = seeded('full');
  const run = data.estate.runs.find((r) => r.end_ev);
  const page = await open('full', run.end_ev);
  try {
    assert.deepEqual(await texts(page, '.facts .k'), ['Time', 'Actor', 'Run', 'Duration', 'Command']);
    assert.match(await text(page, '.facts .v .run'), /claude/);
    assert.match(await text(page, '.facts .v:nth-of-type(4) .mono, .facts'), /\d+s|\d+m/);
  } finally {
    await page.close();
  }
});

test('the open item is watched and its Events tab reads the item window for that node', async () => {
  const page = await open('full', 'S1-P1-ready');
  try {
    await page.eval(`globalThis.log = []; const w = store.watch, s = store.setWindow;
      store.watch = (ids) => { log.push(['watch', ids]); return w(ids); };
      store.setWindow = (n, win) => { log.push(['window', n, win]); return s(n, win); };
      go({ item: 'S1-P1-merging' }); go({ item: 'S1' });`);
    assert.deepEqual(await page.eval('log'), [
      ['watch', ['S1-P1-merging']],
      ['window', 'item', { node: 'S1-P1-merging', subtree: false }],
      ['watch', ['S1']],
      ['window', 'item', { node: 'S1', subtree: true }],
    ]);
    await page.eval(`go({ item: 'S1-P1-merging', tab: 'events' })`);
    const ids = seeded('full').events.events.filter((e) => e.node === 'S1-P1-merging').map((e) => e.id);
    await waitFor(() => page.eval(`document.querySelectorAll('#pbody .erow').length === ${ids.length}`), 'the item window');
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('#pbody .erow')].map((r) => r.dataset.id)`), ids);
  } finally {
    await page.close();
  }
});

test('every body part the server sends is drawn in the panel', async () => {
  const source = fs.readFileSync(`${ROOT}src/taskmanager/web/bodies.py`, 'utf8');
  const parts = [...source.match(/_BODY_PARTS = \(([^)]*)\)/)[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(parts, Object.keys(seeded('full').bodies['S1-P1-landed']).filter((k) => k !== 'sections'));
  const page = await openData(filled(), 'S1-P1-landed');
  // Each probe is true only when the panel draws the part's data from the filled task.
  const probes = {
    node: async () => { await tab('files'); return text(page, '#pbody .sect .mono').then((t) => t === 'figures.txt'); },
    dependency_details: async () => { await tab('relations'); return page.eval(`document.querySelectorAll('#pbody .sect')[0].querySelectorAll('.rrow').length === 1`); },
    dependent_details: async () => { await tab('relations'); return texts(page, '#pbody .rrow .id').then((t) => t.includes('S1-P1-ready')); },
    verifications: async () => { await tab('checks'); return texts(page, '#pbody .crow .mono').then((t) => t.includes('pytest -q')); },
    conditions: async () => { await tab('checks'); return texts(page, '#pbody .crow').then((t) => t.some((x) => x.includes('the freeze lifts'))); },
    findings: async () => { await tab('findings'); return text(page, '#pbody .crow').then((t) => t.includes('The total drops')); },
    notes: async () => { await tab('overview'); return texts(page, '#pbody .mdx').then((t) => t.includes('Totals sum the rows the sources report.')); },
    decisions: async () => { await tab('overview'); return texts(page, '#pbody .crow').then((t) => t.some((x) => x.includes('Ship the wave?') && x.includes('Go now') && x.includes('Ship it after the freeze.'))); },
    steps: async () => { await tab('findings'); return text(page, '#pbody .sect h3').then((t) => t.startsWith('Review round 1')); },
    jobs: async () => page.eval(`[...document.querySelectorAll('.strip .cell')].some((c) => (c.dataset.tip || '').startsWith('merge succeeded'))`),
    lease: async () => text(page, '.facts .v .chip').then((t) => t.includes('agent-lease')),
    wait_cycle: async () => {
      const knot = await open('waitcycle', 'C-P-2');
      try {
        return await knot.eval(`(() => { const ids = [...document.querySelectorAll('[data-part="wait_cycle"] .rrow')].map((r) => r.dataset.id); return ids.length > 2 && ids[0] === ids.at(-1) && ids[0] === 'C-P-2' && document.querySelector('[data-part="wait_cycle"] h3').textContent.startsWith('Wait cycle'); })()`);
      } finally {
        await knot.close();
      }
    },
    // The strip and the header read a node's state from the estate document.
    display: null,
    phase: null,
  };
  const tab = (k) => page.click(`[data-k="${k}"]`);
  try {
    assert.deepEqual(parts.filter((p) => !(p in probes)), [], 'a part with no probe');
    for (const part of parts.filter((p) => probes[p])) assert.ok(await probes[part](), `${part} is drawn`);
  } finally {
    await page.close();
  }
});

test('a wait cycle link opens its node on Enter and a node outside a cycle has no section', async () => {
  const page = await open('waitcycle', 'C-P-2');
  try {
    const ids = await page.eval(`[...document.querySelectorAll('[data-part="wait_cycle"] .rrow')].map((r) => r.dataset.id)`);
    await page.eval(`document.querySelectorAll('[data-part="wait_cycle"] .rrow')[1].focus()`);
    assert.equal(await page.eval(`getComputedStyle(document.activeElement).outlineStyle`), 'solid');
    await page.key('Enter');
    await waitFor(() => page.eval(`location.hash.includes('item=${ids[1]}')`), 'the link opens its node');
    await page.eval(`go({ item: 'A-P-1', tab: null })`);
    assert.equal(await page.eval(`document.querySelector('[data-part="wait_cycle"]')`), null);
  } finally {
    await page.close();
  }
});

test('a node that starts past a released hold lists the holder as a released blocker naming the cycle', async () => {
  const page = await open('released', 'S1-P1-second');
  try {
    const chips = await page.eval(`[...document.querySelectorAll('.facts .chip[data-blocker]')].map((c) => [c.dataset.id, c.dataset.blocker, c.dataset.tip])`);
    assert.deepEqual(chips, [['S1-P1-first', 'released', 'hold on S1-P1-first (core:report.py) released: wait cycle S1-P1-second -> S1-P1-first -> S1-P1-second']]);
  } finally {
    await page.close();
  }
});

const landFixture = JSON.parse(fs.readFileSync(new URL('./fixtures/landing.json', import.meta.url), 'utf8'));

// The fixture's job in a body: `shape` edits a copy of it, and the estate's clock is the fixture's.
function withJob(id, shape = () => {}) {
  const d = structuredClone(seeded('full'));
  d.estate.meta.now = landFixture.now;
  const job = structuredClone(landFixture.job);
  shape(job);
  d.bodies[id].jobs = [job];
  return d;
}

const jobFigures = (page) => page.eval(`[...document.querySelectorAll('#pbody .job .jf > span')].map((s) => [s.children[0].textContent, s.children[1].textContent])`);
const jobBar = (page) => page.eval(`[...document.querySelectorAll('#pbody .job .pbar i')].map((i) => [i.dataset.tip, i.style.background])`);
const jobParts = (page) => page.eval(`[...document.querySelectorAll('#pbody .job .jpt')].map((r) => [r.children[1].textContent, r.children[2].textContent, r.children[3].textContent, r.children[0].className])`);

test('a landed task\'s Jobs tab draws the job header, its figures, its phase bar and every part', async () => {
  const page = await openData(withJob('S1-P1-landed'), 'S1-P1-landed', { tab: 'jobs' });
  try {
    assert.equal(await text(page, '[data-k="jobs"] .n'), '1');
    const at = new Date(landFixture.job.started_at);
    const stamp = `${['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][at.getMonth()]} ${at.getDate()} ${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`;
    assert.deepEqual(await texts(page, '#pbody .job .jh > .mono'), ['land-0123456789ab', 'core → main', stamp]);
    assert.deepEqual(await jobFigures(page), [['Active', '5m 20s'], ['Gate', '3m 25s'], ['Lock', '4s'], ['Parked', '5m 00s']]);
    assert.deepEqual((await jobBar(page)).map(([tip]) => tip), ['Merge tree 20s', 'Checks 3m 00s', 'Parked 5m 00s', 'Checks 1m 00s', 'Merge 1m 00s']);
    assert.deepEqual((await jobBar(page)).map(([, bg]) => bg), ['var(--p-start)', 'var(--p-gate)', 'var(--p-parked)', 'var(--p-gate)', 'var(--p-push)']);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('#pbody .job .jph')].map((r) => [r.children[1].textContent, r.children[3].textContent])`), [['Merge tree', '20s'], ['Checks', '3m 00s'], ['Checks', '1m 00s'], ['Merge', '1m 00s']]);
    assert.deepEqual(await jobParts(page), [
      ['Lock wait', 'branch', '4s', 'ic st-done'],
      ['Gate tip', '', '2m 00s', 'ic st-failed'],
      ['Gate base', 'ran', '30s', 'ic st-done'],
      ['Gate tip', '', '55s', 'ic st-done'],
      ['Checks', '', '58s', 'ic st-done'],
    ]);
    assert.equal(await page.eval(`document.querySelector('#pbody .job .jh .ic').dataset.tip`), 'succeeded');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a parked job counts the stretch since its gate stopped for an agent, up to now', async () => {
  const page = await openData(withJob('S1-P1-landed', (j) => {
    j.state = 'needs_agent';
    j.ended_at = null;
    j.phases = j.phases.slice(0, 2);
  }), 'S1-P1-landed', { tab: 'jobs' });
  try {
    assert.deepEqual(await jobFigures(page), [['Active', '3m 20s'], ['Gate', '2m 30s'], ['Lock', '4s'], ['Parked', '8m 20s']]);
    assert.deepEqual((await jobBar(page)).map(([tip]) => tip), ['Merge tree 20s', 'Checks 3m 00s', 'Parked 8m 20s']);
    assert.equal(await page.eval(`document.querySelector('#pbody .job .jh .ic').dataset.tip`), 'parked');
    assert.equal(await page.eval(`document.querySelectorAll('#pbody .job .jph .ic')[0].dataset.tip`), 'parked');
  } finally {
    await page.close();
  }
});

test('an expired job shows the part the sweep closed, with no time for its still-open phase', async () => {
  const page = await openData(withJob('S1-P1-landed', (j) => {
    j.state = 'expired';
    j.phases = j.phases.slice(0, 3);
    const last = j.phases[2];
    last.ended_at = null;
    last.outcome = null;
    last.parts[0].seconds = 12;
    last.parts[0].ok = false;
    j.ended_at = '2026-01-01T12:08:40Z';
  }), 'S1-P1-landed', { tab: 'jobs' });
  try {
    assert.equal(await page.eval(`document.querySelector('#pbody .job .jh .ic').dataset.tip`), 'expired');
    assert.deepEqual((await jobParts(page)).at(-1), ['Gate tip', '', '12s', 'ic st-failed']);
    assert.equal(await page.eval(`[...document.querySelectorAll('#pbody .job .jph')].at(-1).children[3].textContent`), '');
    assert.equal(await page.eval(`document.querySelectorAll('#pbody .job .pbar i').length`), 3);
  } finally {
    await page.close();
  }
});

test('a job with no record shows empty figures, and a timed-out part shows its icon', async () => {
  const page = await openData(withJob('S1-P1-landed', (j) => {
    j.phases = [];
    j.started_at = null;
    j.ended_at = null;
  }), 'S1-P1-landed', { tab: 'jobs' });
  try {
    assert.deepEqual(await jobFigures(page), [['Active', ''], ['Gate', ''], ['Lock', ''], ['Parked', '']]);
    assert.equal(await page.eval(`document.querySelectorAll('#pbody .job .pbar, #pbody .job .jph').length`), 0);
  } finally {
    await page.close();
  }
  const timed = await openData(withJob('S1-P1-landed', (j) => { j.phases[1].parts[0].timed_out = true; }), 'S1-P1-landed', { tab: 'jobs' });
  try {
    assert.equal((await jobParts(timed))[1][3], 'ic st-failed');
    assert.equal(await timed.eval(`document.querySelectorAll('#pbody .job .jpt')[1].querySelector('.ic').dataset.tip`), 'timed out');
  } finally {
    await timed.close();
  }
});

test('a plan with a landing draws the same Jobs tab, and a task with no job shows a dash', async () => {
  const page = await openData(withJob('S1-P1'), 'S1-P1', { tab: 'jobs' });
  try {
    assert.equal(await text(page, '[data-k="jobs"] .n'), '1');
    assert.deepEqual(await jobFigures(page), [['Active', '5m 20s'], ['Gate', '3m 25s'], ['Lock', '4s'], ['Parked', '5m 00s']]);
  } finally {
    await page.close();
  }
  const two = withJob('S1-P1-landed');
  two.bodies['S1-P1-landed'].jobs.push({ ...structuredClone(landFixture.job), id: 'land-newest', kind: 'command', phases: [] });
  const ordered = await openData(two, 'S1-P1-landed', { tab: 'jobs' });
  try {
    assert.deepEqual(await texts(ordered, '#pbody .job .jh > .mono:nth-child(2)'), ['land-newest', 'land-0123456789ab']);
    assert.deepEqual(await texts(ordered, '#pbody .job .jh .tag'), ['command']);
  } finally {
    await ordered.close();
  }
  const none = await openData(withJob('S1-P1-landed', () => {}), 'S1-P1-ready', { tab: 'jobs' });
  try {
    assert.equal(await text(none, '#pbody .tabs ~ .sec'), '—');
    assert.equal(await none.eval(`document.querySelector('[data-k="jobs"] .n')`), null);
  } finally {
    await none.close();
  }
});

test('a task with 15 dependencies lists every one in Relations, with no +N', async () => {
  const data = seeded('overflow');
  const t = Object.values(data.estate.nodes).find((n) => n.kind === 'task' && n.deps.length >= 15);
  const page = await open('overflow', t.id, { tab: 'relations' });
  try {
    assert.equal(await page.eval(`document.querySelectorAll('#pbody .sect')[0].querySelectorAll('.rrow').length`), t.deps.length);
    assert.equal(await page.eval(`document.querySelector('#pbody .chip.more')`), null);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('an archived task opens with its sections and no holder', async () => {
  const page = await open('full', 'OLD-P-t');
  try {
    assert.equal(await text(page, '.ptitle'), seeded('full').estate.nodes['OLD-P-t'].title);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('#phead .crumbs button')].map((b) => b.dataset.id)`), ['OLD', 'OLD-P']);
    assert.deepEqual(await texts(page, '#pbody .sect h3'), ['Abandonment']);
    assert.equal(await page.eval(`document.querySelector('.facts')`), null);
    assert.equal(await page.eval(`document.querySelector('[data-act="takeback"]')`), null);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('opening moves focus into the panel, every action is a button Enter activates, and closing returns focus to the opener', async () => {
  const page = await open('full', undefined);
  try {
    await page.eval(`(() => { const b = document.createElement('button'); b.id = 'opener'; b.textContent = 'open'; document.body.appendChild(b); b.focus(); go({ item: 'S1-P1-landed' }); })()`);
    assert.equal(await page.eval(`document.getElementById('panel').contains(document.activeElement)`), true);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('#panel [data-act]')].filter((e) => e.tagName !== 'BUTTON' && e.tabIndex < 0).length`), 0);
    await page.eval(`${q('#phead .crumbs button')}.focus()`);
    await page.key('Enter');
    assert.equal((await route(page)).item, 'S1');
    assert.equal(await page.eval(`document.getElementById('panel').contains(document.activeElement)`), true, 'focus stays in the panel after a breadcrumb opens another item');
    await page.eval(`${q('[data-k="events"]')}.focus()`);
    await page.key('Enter');
    assert.equal((await route(page)).tab, 'events');
    assert.equal(await page.eval(`document.activeElement.dataset.k`), 'events', 'a tab keeps focus when it redraws');
    await page.key('Escape');
    assert.equal(await page.eval(`document.activeElement.id`), 'opener');
  } finally {
    await page.close();
  }
});

test('Escape closes an open popover and leaves the panel open', async () => {
  const page = await open('full', 'S1-P1-fixing');
  try {
    await page.eval(`showTip(document.querySelector('.strip .cell.cur'), true)`);
    await page.key('Escape');
    assert.equal((await route(page)).item, 'S1-P1-fixing');
    await page.key('Escape');
    assert.equal((await route(page)).item, undefined);
  } finally {
    await page.close();
  }
});

test('relations fall back to the estate edges until the body arrives', async () => {
  const page = await open('full', 'S1-P1-landed', { tab: 'relations' });
  try {
    await page.eval(`store.body = () => undefined; renderPanel()`);
    assert.deepEqual(await texts(page, '#pbody .rrow .id'), ['S1-P1-ready']);
    assert.deepEqual(await texts(page, '.tabs button.on'), ['Relations1']);
  } finally {
    await page.close();
  }
});

test('a landing job in flight holds the task', async () => {
  const page = await open('full', 'S1-P1-merging');
  try {
    assert.deepEqual(await texts(page, '.facts .v .chip'), ['merger', 'needs agent']);
  } finally {
    await page.close();
  }
});

test('a verification row shows the last run: passed, failed, or pending before any', async () => {
  const at = '2026-11-28T19:25:01+00:00';
  const last = (passed) => ({ passed, timed_out: false, commit_sha: 'a1b2c3d4e5f6', on_own_branch: false, ran_at: at, ran_by: 'cli' });
  for (const [run, cls] of [[last(true), 'st-done'], [last(false), 'st-failed'], [null, 'st-pending']]) {
    const d = filled();
    d.bodies['S1-P1-landed'].verifications[0].last = run;
    const page = await openData(d, 'S1-P1-landed', { tab: 'checks' });
    try {
      assert.equal(await page.eval(`${q('#pbody .sect .crow .ic')}.className.includes(${JSON.stringify(cls)})`), true, cls);
    } finally {
      await page.close();
    }
  }
});

test('the events tab lists only the open node, whatever else the item window still holds', async () => {
  const page = await open('full', 'S1-P1-landed', { tab: 'events' });
  try {
    await waitFor(() => page.eval(`document.querySelectorAll('#pbody .erow').length > 0`), 'rows');
    const other = seeded('full').events.events.find((e) => e.node === 'S1-P1-ready');
    await page.eval(`store.windows.item.events.push(${JSON.stringify(other)}); renderPanel()`);
    assert.equal(await page.eval(`[...document.querySelectorAll('#pbody .erow')].some((r) => r.dataset.id === ${JSON.stringify(other.id)})`), false);
  } finally {
    await page.close();
  }
});

test('a redraw keeps the panel scrolled, and another item starts at the top', async () => {
  const page = await openData(filled(), 'S1-P1-landed', { tab: 'events' });
  try {
    await page.resize(1440, 300);
    await page.eval(`${q('#pbody')}.scrollTop = 60`);
    assert.equal(await page.eval(`${q('#pbody')}.scrollTop`), 60);
    await page.eval('renderPanel()');
    assert.equal(await page.eval(`${q('#pbody')}.scrollTop`), 60);
    await page.eval(`go({ item: 'S1-P1-ready' })`);
    assert.equal(await page.eval(`${q('#pbody')}.scrollTop`), 0, 'another item starts at the top');
  } finally {
    await page.close();
  }
});

test('the edge handle resizes with the arrow keys', async () => {
  const page = await open('full', 'S1-P1-ready');
  try {
    await page.eval(`document.getElementById('pgrab').dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }))`);
    assert.equal(await page.eval(`document.getElementById('panel').getBoundingClientRect().width`), 664);
    await page.eval(`document.getElementById('pgrab').dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))`);
    assert.equal(await page.eval(`document.getElementById('panel').getBoundingClientRect().width`), 640);
  } finally {
    await page.close();
  }
});

test('step names stay whole at the narrowest panel, and rounds and the Merge target show', async () => {
  const page = await open('full', 'S1-P1-fixing');
  try {
    await page.eval(`document.documentElement.style.setProperty('--pw', '420px')`);
    const widths = await page.eval(`[...document.querySelectorAll('.strip .c1 .nm')].map((n) => [n.scrollWidth, n.clientWidth])`);
    assert.ok(widths.length > 0);
    for (const [scroll, client] of widths) assert.ok(scroll <= client, `${scroll} <= ${client}`);
    assert.equal(await text(page, '.strip .cell:last-child .c2'), 'main');
  } finally {
    await page.close();
  }
});

test('a step run more than once shows its rounds', async () => {
  const page = await open('full', 'S1-P1-failing');
  try {
    assert.equal(await text(page, '.strip .cell .c2 .rounds'), '×3');
  } finally {
    await page.close();
  }
});

test('opening a node from a node keeps the tab, and opening a container from a node drops it', async () => {
  const page = await open('full', 'S1-P1-landed', { tab: 'relations' });
  try {
    await page.click('#pbody .rrow');
    assert.deepEqual(await route(page), { view: 'now', item: 'S1-P1-ready', tab: 'relations' });
    await page.click('#phead .crumbs button[data-id="S1-P1"]');
    assert.deepEqual(await route(page), { view: 'now', item: 'S1-P1' });
  } finally {
    await page.close();
  }
});

test('the panel heads each item with its state chip above the bare title', async () => {
  const E = seeded('full').estate.nodes;
  const want = { OLD: 'Abandoned', 'OLD-P-t': 'Abandoned', FIN: 'Done', 'FIN-P-d': 'Deferred', 'FIN-P-s': 'Superseded', 'S1-P1-implementing': 'Implement' };
  for (const [id, label] of Object.entries(want)) {
    const page = await open('full', id);
    try {
      assert.equal(await text(page, '.pstate .stchip .trunc'), label, id);
      assert.equal(await text(page, '.ptitle'), E[id].title, id);
      assert.equal(await page.eval(`!!document.querySelector('.pstate + .ptitle') && document.querySelector('.pstate').compareDocumentPosition(document.querySelector('.ptitle')) === Node.DOCUMENT_POSITION_FOLLOWING`), true, id);
      assert.equal(await page.eval(`document.querySelector('.pstate').querySelectorAll('[tabindex],button,a').length`), 0, id);
      assert.deepEqual(page.errors, []);
    } finally {
      await page.close();
    }
  }
});

test('a store update that changes the open task state redraws the chip', async () => {
  const page = await open('full', 'S1-P1-ready');
  try {
    const before = await text(page, '.pstate .stchip .trunc');
    await page.eval(`(() => { const e = structuredClone(store.estate); e.nodes['S1-P1-ready'].status = 'ABANDONED'; store.estate = e; renderPanel(); })()`);
    assert.equal(await text(page, '.pstate .stchip .trunc'), 'Abandoned');
    assert.notEqual(before, 'Abandoned');
  } finally {
    await page.close();
  }
});

test('a plan lists its deferred and superseded tasks with their end states', async () => {
  const page = await open('full', 'FIN-P');
  try {
    const rows = await page.eval(`[...document.querySelectorAll('#pbody [data-id]')].map((r) => [r.dataset.id, r.querySelector('[role=img]')?.getAttribute('aria-label')])`);
    assert.deepEqual(rows.sort(), [['FIN-P-d', 'Deferred'], ['FIN-P-s', 'Superseded'], ['FIN-P-t', 'Done']]);
  } finally {
    await page.close();
  }
});
