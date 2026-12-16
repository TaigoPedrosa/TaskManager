import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { loadPage, servedPage } from './dom.mjs';
import { seeded, withLandedRuns } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;
const COLS = ['waiting', 'implement', 'review', 'fix', 'merge', 'done'];
const NAMES = ['Waiting on you', 'Implement', 'Review', 'Fix', 'Merge', 'Done'];

async function withPage(opts, fn) {
  const page = await openPage(opts);
  try {
    const out = await fn(page);
    assert.deepEqual(page.errors, []);
    return out;
  } finally {
    await page.close();
  }
}

const rect = (page, sel) => page.eval(`(() => { const r = ${q(sel)}.getBoundingClientRect(); return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height }; })()`);
const route = (page) => page.eval('JSON.stringify(route)').then(JSON.parse);
const ids = (page, col) => page.eval(`${qa(`.col[data-col="${col}"] .card`)}.map((c) => c.dataset.id)`);

const near = (a, b, tol, what) => assert.ok(Math.abs(a - b) <= tol, `${what}: ${a} vs ${b}`);

test('the full fixture fills every column and Waiting on you holds a decision, a held task and a failed task', async () => {
  const { estate } = seeded('full');
  await withPage({ variant: 'full' }, async (page) => {
    assert.deepEqual(await page.eval(`${qa('.colhead > span:not(.n):not(.grow):not(.ic)')}.map((e) => e.textContent)`), NAMES);
    assert.deepEqual(await page.eval(`${qa('.col')}.map((c) => c.dataset.col)`), COLS);
    for (const col of COLS) assert.ok((await ids(page, col)).length > 0, col);
    const waiting = await ids(page, 'waiting');
    const folded = estate.decisions.filter((d) => d.state === 'open' && d.holds.includes(d.subject)).map((d) => d.id);
    const open = estate.decisions.filter((d) => d.state === 'open' && !folded.includes(d.id)).map((d) => d.id);
    assert.deepEqual(folded, ['decision-D1']);
    assert.deepEqual(waiting.filter((id) => id.startsWith('decision-')), open);
    assert.ok(waiting.includes('S1-P1-held') && waiting.includes('S1-P1-failing'));
    assert.deepEqual(await ids(page, 'implement'), ['S1-P1-implementing']);
    assert.deepEqual(await ids(page, 'review'), ['S1-P1-reviewing', 'S2']);
    assert.deepEqual(await ids(page, 'fix'), ['S1-P1-fixing', 'S1-P1-investigating', 'S1-P1-owed']);
    assert.deepEqual((await ids(page, 'merge')).sort(), ['S1-P1-merging', 'S1-P1-queued', 'S1-P3']);
    assert.ok((await ids(page, 'done')).includes('S1-P1-landed'));
    assert.equal(await page.eval(`${qa('.col:not([data-col="waiting"]) .card .l1 svg')}.length`), 0);
    assert.equal(await page.eval(`${qa('.col[data-col="waiting"] .card .l1 > .ic')}.length`), waiting.length);
    assert.equal(await text(page, '.col[data-col="waiting"] .colhead .n'), String(waiting.length));
    assert.equal(await text(page, `.card[data-id="S1-P1-held"] .btn`), 'Take back');
    assert.equal(await text(page, `.card[data-id="decision-keep"] .btn`), 'Answer');
    assert.equal(await text(page, `.card[data-id="S1-P1-failing"] .l3`), 'merge failedAnswer');
    assert.equal(await text(page, `.card[data-id="S1-P1-landed"] .l3`), 'S1');
  });
});

const text = (page, sel) => page.eval(`${q(sel)}?.textContent.trim() ?? null`);

test('the empty fixture draws every column with no card and Ahead with nothing in it', async () => {
  await withPage({ variant: 'empty' }, async (page) => {
    assert.equal(await page.eval(`${qa('.col')}.length`), 6);
    assert.equal(await page.eval(`${qa('.card')}.length`), 0);
    assert.equal(await page.eval(`${qa('.colhead .n')}.length`), 0);
    assert.equal(await page.eval(`${qa('#ahead .wrow')}.length`), 0);
    assert.equal(await page.eval(`${qa('#ahead .hd .n')}.length`), 0);
    assert.equal(await page.eval(`${qa('.colfade:not(.off)')}.length`), 0);
  });
});

test('at 1440 the columns fill the board, Waiting on you is 1.4 times a step column and a rule follows it', async () => {
  await withPage({ variant: 'full', width: 1440, }, async (page) => {
    const cols = await page.eval(`${qa('.col')}.map((c) => { const r = c.getBoundingClientRect(); return { left: r.left, right: r.right, width: r.width }; })`);
    const board = await page.eval(`(() => { const b = ${q('#board')}; const s = getComputedStyle(b); const r = b.getBoundingClientRect(); return { left: r.left + parseFloat(s.paddingLeft), width: b.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight), scroll: b.scrollWidth, client: b.clientWidth }; })()`);
    near(cols[0].left, board.left, 1, 'first column starts at the content edge');
    near(cols[5].right - cols[0].left, board.width, 1, 'columns span the content width');
    for (const c of cols.slice(2)) near(c.width, cols[1].width, 1, 'step columns are equal');
    near(cols[0].width, 1.4 * cols[1].width, 1, 'Waiting on you is 1.4 times a step column');
    near(cols[1].left - cols[0].right, 2 * (cols[2].left - cols[1].right), 0.5, 'the gap after Waiting on you is twice a step gap');
    assert.equal(board.scroll, board.client);
    const rule = await page.eval(`(() => { const s = getComputedStyle(${q('.col[data-col="waiting"]')}, '::after'); return { width: s.width, position: s.position, right: s.right, height: s.height, bg: s.backgroundColor }; })()`);
    assert.equal(rule.width, '1px');
    assert.equal(rule.position, 'absolute');
    near(parseFloat(rule.right), -(cols[1].left - cols[0].right) / 2, 0.5, 'the rule sits in the middle of the wide gap');
    assert.equal(rule.bg, 'rgb(229, 232, 235)');
    const col = await rect(page, '.col[data-col="waiting"]');
    near(parseFloat(rule.height), col.height, 1, 'the rule runs the column height');
  });
});

test('at 1000 the board scrolls sideways, step columns are 160 and Waiting on you is 220', async () => {
  await withPage({ variant: 'full', width: 1000 }, async (page) => {
    const m = await page.eval(`(() => { const b = ${q('#board')}; return { scroll: b.scrollWidth, client: b.clientWidth, w: ${qa('.col')}.map((c) => c.getBoundingClientRect().width) }; })()`);
    assert.ok(m.scroll > m.client, `${m.scroll} > ${m.client}`);
    assert.deepEqual(m.w.map(Math.round), [220, 160, 160, 160, 160, 160]);
  });
});

test('a card is 118 tall and keeps two title lines and its button row inside', async () => {
  const data = structuredClone(seeded('full'));
  const long = 'A title long enough that it wraps onto a second line inside a narrow column of the board';
  data.estate.nodes['S1-P1-held'].title = long;
  data.estate.nodes['S1-P1-implementing'].title = long;
  await withOpen(data, async (page) => {
    const cards = await page.eval(`${qa('.card')}.map((c) => { const r = c.getBoundingClientRect(); const t = c.querySelector('.t'); const l3 = c.querySelector('.l3').getBoundingClientRect(); return { id: c.dataset.id, h: r.height, bottom: r.bottom, l3: l3.bottom, lines: Math.round(t.getBoundingClientRect().height / parseFloat(getComputedStyle(t).lineHeight)), full: t.scrollHeight > t.clientHeight }; })`);
    for (const c of cards) {
      assert.equal(c.h, 118, c.id);
      assert.ok(c.l3 <= c.bottom, `${c.id}: button row inside`);
    }
    const held = cards.find((c) => c.id === 'S1-P1-held');
    assert.equal(held.lines, 2);
    assert.ok(held.full, 'the third line is clipped, both shown');
    assert.ok(await page.eval(`${q('.card[data-id="S1-P1-held"] .btn')}.getBoundingClientRect().bottom <= ${q('.card[data-id="S1-P1-held"]')}.getBoundingClientRect().bottom`));
  });
});

function withOpen(data, fn, { path = '/#/now', width = 1440 } = {}) {
  const html = pageWith(data);
  return withPage({ html, path, width }, fn);
}

function pageWith(data) {
  const html = servedPage();
  const at = html.indexOf('<script');
  return `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
}

test('opening a Landed card docks the panel, scrolls the board clear of it and the close button closes it', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    const ahead = await rect(page, '#ahead');
    assert.equal(await page.eval(`${q('#board')}.scrollLeft`), 0);
    await page.click('.card[data-id="S1-P1-landed"]');
    await waitFor(() => page.eval(`document.body.classList.contains('docked')`), 'the panel');
    assert.deepEqual(await route(page), { view: 'now', item: 'S1-P1-landed' });
    await waitFor(() => page.eval(`${q('#board')}.scrollLeft > 0`), 'the board to scroll');
    const m = await page.eval(`(() => { const col = ${q('.col[data-col="done"]')}.getBoundingClientRect(); const p = ${q('#panel')}.getBoundingClientRect(); const body = ${q('.col[data-col="done"] .colbody')}.getBoundingClientRect(); const c = ${q('.card[data-id="S1-P1-landed"]')}.getBoundingClientRect(); const s = getComputedStyle(${q('#scrim')}); return { colRight: col.right, colLeft: col.left, panelRight: p.right, scrim: s.display, bg: s.backgroundColor, inside: c.top >= body.top && c.bottom <= body.bottom, sel: ${q('.card[data-id="S1-P1-landed"]')}.classList.contains('sel') }; })()`);
    assert.ok(m.colLeft >= m.panelRight + 16, `${m.colLeft} >= ${m.panelRight + 16}`);
    assert.equal(m.scrim, 'block');
    assert.equal(m.bg, 'rgba(15, 20, 25, 0.34)');
    assert.ok(m.inside);
    assert.ok(m.sel);
    assert.deepEqual(await rect(page, '#ahead'), ahead);

    const left = await page.eval(`${q('#board')}.scrollLeft`);
    await page.eval('draw()');
    assert.equal(await page.eval(`${q('#board')}.scrollLeft`), left);

    await page.click('#panel [data-act="close"]');
    await waitFor(() => page.eval(`!document.body.classList.contains('docked')`), 'the panel to close');
    assert.equal((await route(page)).item, undefined);
  });
});

test('opening a Waiting on you card puts its column 16 px right of the panel', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.click('.card[data-id="decision-keep"]');
    await waitFor(() => page.eval(`document.body.classList.contains('docked')`), 'the panel');
    const [col, panel] = [await rect(page, '.col[data-col="waiting"]'), await rect(page, '#panel')];
    near(col.left, panel.right + 16, 1, 'the Waiting column clears the panel');
    assert.equal(await page.eval(`${q('.card[data-id="decision-keep"]')}.classList.contains('sel')`), true);
  });
});

test('Enter on a focused card opens it, and every card and control can be reached by Tab', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.eval(`${q('.card[data-id="S1-P1-reviewing"]')}.focus()`);
    await page.key('Enter');
    assert.equal((await route(page)).item, 'S1-P1-reviewing');
    await page.key('Escape');
    const stops = await page.eval(`${qa('#main .card, #main button, #main #split')}.map((e) => e.tabIndex)`);
    assert.ok(stops.length > 10);
    assert.ok(stops.every((t) => t >= 0));
    await page.eval(`${q('#main .card')}.focus()`);
    const reached = new Set();
    for (let i = 0; i < 12; i++) {
      await page.key('Tab');
      reached.add(await page.eval(`document.activeElement.className.split(' ')[0] + ':' + (document.activeElement.dataset.id ?? '')`));
    }
    assert.ok([...reached].some((r) => r.startsWith('card:')));
    assert.ok([...reached].some((r) => r.startsWith('btn:')));
  });
});

test('the cards of a column below the fold are counted and the count goes at the bottom', async () => {
  await withPage({ variant: 'full', height: 640 }, async (page) => {
    const m = await page.eval(`(() => { const c = ${q('.col[data-col="waiting"]')}; const b = c.querySelector('.colbody'); const f = c.querySelector('.colfade'); return { more: b.scrollHeight > b.clientHeight, off: f.classList.contains('off'), n: f.textContent, op: getComputedStyle(f).opacity, h: b.clientHeight, total: b.children.length }; })()`);
    assert.ok(m.more, 'the fixture overflows Waiting on you');
    assert.equal(m.off, false);
    const visible = await page.eval(`${qa('.col[data-col="waiting"] .card')}.filter((c) => c.getBoundingClientRect().bottom <= ${q('.col[data-col="waiting"] .colbody')}.getBoundingClientRect().bottom).length`);
    assert.equal(m.n, `+${m.total - visible}`);
    await page.eval(`${q('.col[data-col="waiting"] .colbody')}.scrollTop = 1e6`);
    await waitFor(() => page.eval(`${q('.col[data-col="waiting"] .colfade')}.classList.contains('off')`), 'the count to go');
    await waitFor(() => page.eval(`getComputedStyle(${q('.col[data-col="waiting"] .colfade')}).opacity === '0'`), 'the fade to go');
    const top = await page.eval(`${q('.col[data-col="waiting"] .colbody')}.scrollTop`);
    await page.eval('draw()');
    assert.equal(await page.eval(`${q('.col[data-col="waiting"] .colbody')}.scrollTop`), top);
  });
});

test('the count of a column is hiddenCount over the heights a test sets', () => {
  const page = loadPage({ url: '/export.html#/now', beforeScripts: (w) => { w.STATIC_DATA = seeded('full'); } });
  const body = page.$('.col[data-col="waiting"] .colbody');
  const fade = page.$('.col[data-col="waiting"] .colfade');
  const cards = body.querySelectorAll('.card');
  assert.ok(cards.length >= 3);
  cards.forEach((c) => { c.rect = { left: 0, top: 0, width: 200, height: 118 }; });
  body.clientHeight = 118 * 2 + 8;
  body.scrollHeight = cards.length * 126;
  body.dispatchEvent(new page.window.Event('scroll'));
  assert.equal(fade.classList.contains('off'), false);
  assert.equal(fade.textContent, `+${cards.length - 2}`);
  body.scrollTop = 1e6;
  assert.equal(fade.classList.contains('off'), true);
  assert.equal(fade.textContent, '+0');
});

test('Ahead lists waiting tasks by wave, tones a ready chip and shows the open item as selected', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    // The seeded steps ran one after another, so each ended step takes a wave of its own and the waiting tasks begin later than parallel runs would place them.
    const rows = await page.eval(`${qa('#ahead .wrow')}.map((r) => [r.querySelector('.wl').textContent.trim(), ${'[...r.querySelectorAll(".chip")]'}.map((c) => c.querySelector('span:not(.ic)').textContent)])`);
    assert.deepEqual(rows, [['29', ['S1-P1-ready']], ['31', ['S1-P1-blocked', 'S1-P1-overlap']], ['33', ['S1-P1-waiting', 'S1-P2-inherited']], ['35', ['S1-P1', 'S1-P2']], ['36', ['S1']]]);
    assert.equal(await text(page, '#ahead .hd .n'), '8');
    const tone = await page.eval(`(() => { const s = getComputedStyle(${q('#ahead .chip[data-id="S1-P1-ready"]')}); return [s.backgroundColor, s.borderColor, s.color]; })()`);
    assert.deepEqual(tone, ['rgb(234, 246, 238)', 'rgb(191, 227, 203)', 'rgb(30, 107, 58)']);
    const plain = await page.eval(`getComputedStyle(${q('#ahead .chip[data-id="S1-P1-blocked"]')}).backgroundColor`);
    assert.equal(plain, 'rgb(255, 255, 255)');
    await page.click('#ahead .chip[data-id="S1-P1-ready"]');
    await waitFor(() => page.eval(`document.body.classList.contains('docked')`), 'the panel');
    assert.equal((await route(page)).item, 'S1-P1-ready');
    const sel = await page.eval(`(() => { const c = ${q('#ahead .chip[data-id="S1-P1-ready"]')}; const s = getComputedStyle(c); return [c.classList.contains('sel'), c.classList.contains('rdy'), s.backgroundColor, s.borderColor]; })()`);
    assert.deepEqual(sel, [true, false, 'rgb(238, 243, 252)', 'rgb(30, 91, 214)']);
  });
});

test('Ahead resizes by its split, keeps the size across a redraw and collapses by its chevron', async () => {
  await withPage({ variant: 'full', height: 900 }, async (page) => {
    const h0 = (await rect(page, '#ahead')).height;
    near(h0, Math.round((900 - 48) * 0.36), 1, 'the default size');
    assert.equal(await page.eval(`getComputedStyle(${q('#split .grip')}).opacity`), '0');
    const drag = (y) => page.eval(`(() => { const s = ${q('#split')}; const ev = (t, clientY) => new PointerEvent(t, { clientY, bubbles: true, pointerId: 1 }); s.dispatchEvent(ev('pointerdown', ${h0})); window.dispatchEvent(ev('pointermove', ${y})); window.dispatchEvent(ev('pointerup', ${y})); })()`);
    const bottom = (await rect(page, '#ahead')).bottom;
    await drag(bottom - 200 - 4);
    const h1 = (await rect(page, '#ahead')).height;
    near(h1, 200, 1, 'the dragged size');
    await page.eval('draw()');
    assert.equal((await rect(page, '#ahead')).height, h1);

    await page.click('#ahead .hd .iconbtn');
    assert.equal((await rect(page, '#ahead')).height, 40);
    const hd = await rect(page, '#ahead .hd');
    const chev = await rect(page, '#ahead .hd .iconbtn');
    near(chev.right, hd.right - 24, 1, 'the chevron is right-aligned');
    assert.equal(await page.eval(`${q('#ahead .hd .iconbtn')}.getAttribute('aria-expanded')`), 'false');
    await page.eval('draw()');
    assert.equal((await rect(page, '#ahead')).height, 40);
    await page.click('#ahead .hd .iconbtn');
    assert.equal((await rect(page, '#ahead')).height, h1);

    await page.eval(`${q('#split')}.focus()`);
    await page.key('ArrowUp');
    near((await rect(page, '#ahead')).height, h1 + 24, 1, 'the key grows Ahead');
    assert.equal(await page.eval(`document.activeElement.id`), 'split');
  });
});

test('a chip row that overflows ends in +N, which opens the whole row', async () => {
  await withPage({ variant: 'overflow' }, async (page) => {
    const rows = await page.eval(`${qa('#ahead .chips')}.map((r) => ({ key: r.dataset.row, more: r.querySelector('.chip.more')?.textContent ?? null, chips: r.querySelectorAll('.chip:not(.more)').length, right: Math.max(...[...r.children].map((c) => c.getBoundingClientRect().right)), edge: r.getBoundingClientRect().right }))`);
    const cut = rows.filter((r) => r.more);
    assert.ok(cut.length > 0);
    for (const r of rows) assert.ok(r.right <= r.edge + 1, `${r.key} stays inside`);
    const total = seeded('overflow').estate.nodes;
    const first = cut[0];
    const all = Object.values(total).filter((n) => n.kind === 'task' && n.sched.find((s) => s[2] === 'planned')?.[0] === Number(first.key.slice(1))).length;
    assert.equal(first.more, `+${all - first.chips}`);
    await page.click(`#ahead .chips[data-row="${first.key}"] .chip.more`);
    assert.equal(await page.eval(`${q(`#ahead .chips[data-row="${first.key}"]`)}.querySelectorAll('.chip:not(.more)').length`), all);
    assert.equal(await page.eval(`${q(`#ahead .chips[data-row="${first.key}"]`)}.classList.contains('open')`), true);
    assert.equal(await page.eval(`${q(`#ahead .chips[data-row="${first.key}"]`)}.querySelector('.more')`), null);
  });
});

test('long titles and ids stay inside the column', async () => {
  await withPage({ data: withLandedRuns(seeded('overflow'), 22) }, async (page) => {
    assert.equal(await page.eval(`${qa('.col[data-col="done"] .card')}.length`), 22);
    const m = await page.eval(`${qa('.card')}.map((c) => { const col = c.closest('.col').getBoundingClientRect(); const r = c.getBoundingClientRect(); return { inside: r.left >= col.left - 1 && r.right <= col.right + 1, t: c.querySelector('.t').getBoundingClientRect().right <= r.right }; })`);
    assert.ok(m.length > 0);
    assert.ok(m.every((x) => x.inside && x.t));
    assert.equal(await page.eval(`document.documentElement.scrollWidth <= innerWidth`), true);
  });
});

test('the bell turns notifications on and off through the store', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.eval(`globalThis.calls = []; store.setNotify = async (on) => { calls.push(on); store.notify = on; return on; }`);
    const bell = '.col[data-col="waiting"] .colhead .iconbtn';
    assert.equal(await page.eval(`${q(bell)}.getAttribute('aria-pressed')`), 'false');
    await page.click(bell);
    await waitFor(() => page.eval(`${q(bell)}.getAttribute('aria-pressed') === 'true'`), 'the bell to turn on');
    assert.equal(await page.eval(`${q(bell)}.classList.contains('on')`), true);
    await page.click(bell);
    await waitFor(() => page.eval(`${q(bell)}.getAttribute('aria-pressed') === 'false'`), 'the bell to turn off');
    assert.deepEqual(await page.eval('calls'), [true, false]);
  });
});

test('Take back asks the store for the lease and does not open the card', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.eval(`globalThis.calls = []; store.takeBack = async (id) => { calls.push(id); }`);
    await page.click('.card[data-id="S1-P1-held"] .btn');
    assert.deepEqual(await page.eval('calls'), ['S1-P1-held']);
    assert.equal((await route(page)).item, undefined);
  });
});

test('a card of a task with several rounds shows its count', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    const rounds = await page.eval(`${qa('.card .rounds')}.map((e) => [e.closest('.card').dataset.id, e.textContent])`);
    const { estate } = seeded('full');
    const want = ['S1-P1-fixing', 'S1-P1-reviewing', 'S1-P1-implementing'].map((id) => [id, estate.runs.filter((r) => r.node === id && r.step === (id.endsWith('fixing') ? 'fix' : id.endsWith('reviewing') ? 'review' : 'implement')).length]).filter(([, n]) => n > 1).map(([id, n]) => [id, `×${n}`]);
    assert.deepEqual(rounds.sort(), want.sort());
  });
});

test('a redraw never scrolls the board back to the opened card', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.click('.card[data-id="S1-P1-landed"]');
    await waitFor(() => page.eval(`${q('#board')}.scrollLeft > 0`), 'the board to scroll');
    await page.eval(`${q('#board')}.scrollLeft = 0`);
    await waitFor(() => page.eval('NW.left === 0'), 'the scroll to be recorded');
    await page.eval('draw()');
    assert.equal(await page.eval(`${q('#board')}.scrollLeft`), 0);
  });
});

test('a landed task older than a day leaves the Done column', async () => {
  const data = structuredClone(seeded('full'));
  const day = 86400000;
  const now = Date.parse(data.estate.meta.now);
  const run = data.estate.runs.filter((r) => r.node === 'S1-P1-landed' && r.step === 'merge').at(-1);
  run.end = new Date(now - day - 60000).toISOString();
  run.start = new Date(now - day - 120000).toISOString();
  await withOpen(data, async (page) => {
    assert.ok(!(await ids(page, 'done')).includes('S1-P1-landed'));
  });
});

test('waves past the sixth fold into one row of containers with their task counts', async () => {
  const data = structuredClone(seeded('overflow'));
  const tasks = Object.values(data.estate.nodes).filter((n) => n.kind === 'task' && n.status === 'READY');
  Object.values(data.estate.nodes).filter((n) => n.kind !== 'task').forEach((n) => {
    n.sched = [];
  });
  tasks.forEach((t, i) => {
    t.sched = [[1 + (i % 9), 'implement', 'planned'], [20, 'merge', 'planned']];
  });
  await withOpen(data, async (page) => {
    const rows = await page.eval(`${qa('#ahead .wrow')}.map((r) => r.querySelector('.wl').textContent.trim())`);
    assert.deepEqual(rows, ['1', '2', '3', '4', '5', '6', '7, 9']);
    const parents = new Set(tasks.filter((t, i) => i % 9 >= 6).map((t) => t.parent));
    assert.equal(await page.eval(`${qa('#ahead .chips[data-row="far"] .chip:not(.more)')}.length`), parents.size);
    const counts = await page.eval(`${qa('#ahead .chips[data-row="far"] .chip:not(.more) .sec')}.map((e) => Number(e.textContent))`);
    assert.equal(counts.reduce((a, b) => a + b, 0), tasks.filter((t, i) => i % 9 >= 6).length);
  });
});

test('Enter on a button inside a card presses that button alone', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.eval(`globalThis.calls = []; store.takeBack = async (id) => { calls.push(id); }`);
    await page.eval(`${q('.card[data-id="S1-P1-held"] .btn')}.focus()`);
    await page.key('Enter');
    assert.deepEqual(await page.eval('calls'), ['S1-P1-held']);
    assert.equal((await route(page)).item, undefined);
  });
});

test('Landed lists the latest landing first', async () => {
  const data = structuredClone(seeded('full'));
  const twin = structuredClone(data.estate.nodes['S1-P1-landed']);
  twin.id = 'S1-P1-landed-later';
  data.estate.nodes[twin.id] = twin;
  data.estate.nodes[twin.parent].children.push(twin.id);
  const merge = data.estate.runs.find((r) => r.node === 'S1-P1-landed' && r.step === 'merge');
  data.estate.runs.push({ ...merge, id: 'h99', node: twin.id, start: new Date(Date.parse(merge.end) + 60000).toISOString(), end: new Date(Date.parse(merge.end) + 120000).toISOString() });
  await withOpen(data, async (page) => {
    assert.deepEqual(await ids(page, 'done'), ['S1-P1-landed-later', 'S1-P3-t', 'S2-Q', 'S2-P', 'FIN', 'S1-P1-landed']);
  });
});

test('a task on its second round of a step shows the round count', async () => {
  const data = structuredClone(seeded('full'));
  const live = data.estate.runs.find((r) => r.node === 'S1-P1-implementing');
  const earlier = Date.parse(live.start) - 60000;
  data.estate.runs.push({ ...live, id: 'h98', round: 1, start: new Date(earlier - 60000).toISOString(), end: new Date(earlier).toISOString(), outcome: 'complete' });
  data.estate.runs.sort((a, b) => Date.parse(a.start) - Date.parse(b.start));
  await withOpen(data, async (page) => {
    assert.equal(await text(page, '.card[data-id="S1-P1-implementing"] .rounds'), '×2');
  });
});

test('an opened card below the fold of its column is scrolled into view', async () => {
  const last = 'S1-P1-held';
  await withPage({ variant: 'full', height: 640, path: `/#/now?item=${last}` }, async (page) => {
    const m = await page.eval(`(() => { const c = ${q(`.card[data-id="${last}"]`)}.getBoundingClientRect(); const b = ${q('.col[data-col="waiting"] .colbody')}.getBoundingClientRect(); return [c.top >= b.top, c.bottom <= b.bottom + 1]; })()`);
    assert.deepEqual(m, [true, true]);
    assert.ok(await page.eval(`${q('.col[data-col="waiting"] .colbody')}.scrollTop > 0`));
  });
});
