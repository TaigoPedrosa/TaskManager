import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;
const texts = (page, sel) => page.eval(`${qa(sel)}.map((e) => e.textContent.trim())`);
const pad = (n) => String(n).padStart(2, '0');
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const monthDayTime = (t) => `${MON[new Date(t).getMonth()]} ${new Date(t).getDate()} ${pad(new Date(t).getHours())}:${pad(new Date(t).getMinutes())}`;
const localInput = (t) => `${new Date(t).getFullYear()}-${pad(new Date(t).getMonth() + 1)}-${pad(new Date(t).getDate())}T${pad(new Date(t).getHours())}:${pad(new Date(t).getMinutes())}`;

async function openData(data, { width = 1440, height = 900 } = {}) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  const opened = await openPage({ html: page, path: '/#/stats', width, height });
  await waitFor(() => opened.eval(`!!${q('.statspage')}`), 'the stats page');
  return opened;
}

// `overflow` holds many tasks and no runs: every task gets a landed lifecycle over the 25 days
// before `meta.now`, so the day charts hold more bars than fit and the lead list more rows.
function overflowRuns() {
  const data = structuredClone(seeded('overflow'));
  const now = Date.parse(data.estate.meta.now);
  const tasks = Object.values(data.estate.nodes).filter((n) => n.kind === 'task');
  const H = 3600000;
  data.estate.runs = tasks.flatMap((t, i) => {
    const day = now - (1 + (i % 25)) * 24 * H;
    return [['implement', 0, 2, 'complete'], ['review', 2, 3, 'approve'], ['merge', 3, 4, 'landed']].map(([step, a, b, outcome]) => ({
      id: `r${i}${step[0]}`, node: t.id, step, round: 1, start: new Date(day + a * H).toISOString(), end: new Date(day + b * H).toISOString(),
      outcome, agent: 'a', model: 'sonnet', route: 'standard', tier: 'standard', harness: 'claude-code', wave: 1, start_ev: `s${i}${step[0]}`, end_ev: `e${i}${step[0]}`,
    }));
  }).sort((x, y) => Date.parse(x.start) - Date.parse(y.start) || (x.id < y.id ? -1 : 1));
  return data;
}

const runsOf = (data) => data.estate.runs.map((r) => ({ ...r, s: Date.parse(r.start), e: r.end ? Date.parse(r.end) : null }));

test('the default state shows six tiles with the fixture figures and a window of the past 7 days', async () => {
  const data = seeded('full');
  const now = Date.parse(data.estate.meta.now);
  const runs = runsOf(data);
  const landed = runs.filter((r) => r.step === 'merge' && r.outcome === 'landed' && data.estate.nodes[r.node].kind === 'task').length;
  const firstPass = runs.filter((r) => r.step === 'review' && r.round === 1 && r.e);
  const open = data.estate.decisions.filter((d) => d.state === 'open').length;
  const page = await openData(data);
  try {
    assert.deepEqual(await texts(page, '.tile .tl'), ['Landed', 'Lead time', 'Agent time', 'Parallelism', 'First-pass review', 'Waiting on you']);
    const values = await texts(page, '.tile .tv');
    assert.equal(values[0], String(landed));
    assert.equal(values[4], `${firstPass.filter((r) => r.outcome === 'approve').length} of ${firstPass.length}`);
    assert.equal(values[5], `${open} open`);
    assert.ok(landed > 0 && firstPass.length > 1 && open > 0);
    assert.ok((await page.eval(`${qa('.tile .tg')}.every((g) => g.children.length > 0)`)), 'every tile draws its graph');
    assert.equal(await page.eval(q('[data-st="win"] span').concat('.textContent')), 'Past 7 days');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('the Agent time tile adds each run clipped to the window and the open ones to now', async () => {
  const data = seeded('full');
  const now = Date.parse(data.estate.meta.now);
  const sum = runsOf(data).reduce((a, r) => a + Math.max(0, Math.min(r.e ?? now, now) - r.s), 0);
  const page = await openData(data);
  try {
    const shown = await page.eval(`${qa('.tile .tv')}[2].textContent`);
    assert.equal(shown, await page.eval(`pnDur(${sum})`));
    assert.ok(sum > 0);
  } finally {
    await page.close();
  }
});

test('the columns are 8 and 4 of 12 and their heights do not follow each other', async () => {
  const page = await openData(overflowRuns());
  try {
    const m = await page.eval(`(() => {
      const [l, r] = ${qa('.cols2 > div')}.map((e) => e.getBoundingClientRect());
      const tiles = ${qa('.tile')}.map((e) => e.getBoundingClientRect());
      const sum = (col) => ${qa('.cols2 > div')}[col].children.length;
      return { l: l.width, r: r.width, lh: l.height, rh: r.height, tile: tiles[0].width, tileTop: new Set(tiles.map((t) => Math.round(t.top))).size, cols: [sum(0), sum(1)] };
    })()`);
    assert.ok(m.l > m.r * 1.8 && m.l < m.r * 2.2, `8:4 columns, got ${m.l}:${m.r}`);
    assert.notEqual(Math.round(m.lh), Math.round(m.rh));
    assert.equal(m.tileTop, 1, 'six tiles on one row');
    assert.deepEqual(m.cols, [4, 4]);
    assert.equal(await page.eval(`getComputedStyle(${q('.cols2')}).alignItems`), 'start');
    assert.deepEqual(await page.eval(`${qa('.cols2 > div:first-child .chart h3')}.map((h) => h.firstChild.textContent)`), ['Agent time per day', 'Lead time per task', 'By spec', 'By harness']);
    assert.deepEqual(await page.eval(`${qa('.cols2 > div:last-child .chart h3')}.map((h) => h.firstChild.textContent)`), ['Where agent time goes', 'Landed per day', 'Longest waits', 'By tier']);
  } finally {
    await page.close();
  }
});

test('the overflow variant scrolls the lead list inside itself and keeps the page from scrolling sideways', async () => {
  const data = seeded('overflow');
  const landed = new Set(data.estate.runs.filter((r) => r.step === 'merge' && r.outcome === 'landed').map((r) => r.node));
  const page = await openData(data);
  try {
    const m = await page.eval(`(() => {
      const lead = ${q('.cbody')};
      return { lead: [lead.scrollHeight, lead.clientHeight, lead.children.length], page: [document.documentElement.scrollWidth, innerWidth] };
    })()`);
    assert.ok(landed.size > 18);
    assert.equal(m.lead[2], landed.size);
    assert.ok(m.lead[0] > m.lead[1], 'the lead list scrolls');
    assert.equal(m.lead[1], 480);
    assert.ok(m.page[0] <= m.page[1], 'the page itself does not scroll sideways');
  } finally {
    await page.close();
  }
});

test('each day chart draws the last 14 days of a 30-day window, oldest first', async () => {
  const data = overflowRuns();
  const page = await openData(data);
  try {
    await page.eval(`(() => { ST.win = { p: '30d' }; draw(); })()`);
    const days = await page.eval(`(() => {
      const F = figures({ from: stRange(store.estate)[0], to: stRange(store.estate)[1] }, {}, store.estate);
      return { all: F.days.filter((d) => F.byDayStep[d]).length, last: F.days.slice(-14).map(stDayLabel), older: stDayLabel(F.days.slice(-15)[0]) };
    })()`);
    assert.ok(days.all >= 20, 'the fixture spans at least 20 distinct days');
    assert.equal(days.last.length, 14);
    const chart = (title) => `${qa('.chart')}.find((c) => c.querySelector('h3').firstChild.textContent === ${JSON.stringify(title)})`;
    const labels = await page.eval(`[...${chart('Agent time per day')}.querySelectorAll('.vx span')].map((s) => s.textContent)`);
    assert.deepEqual(labels, days.last);
    assert.ok(!labels.includes(days.older), 'the 15th-newest day is absent');
    assert.equal(await page.eval(`${chart('Landed per day')}.querySelectorAll('.vb .c').length`), 14);
  } finally {
    await page.close();
  }
});

test('the window picker offers the presets, a preset asks the store for no window and the button names it', async () => {
  const data = seeded('full');
  const page = await openData(data);
  try {
    await page.eval(`(() => { window.__asked = []; const o = store.setWindow; store.setWindow = (n, w) => { __asked.push([n, w]); return o(n, w); }; })()`);
    await page.click('[data-st="win"]');
    assert.deepEqual(await texts(page, '.pop .preset'), ['Past hour', 'Past 4 hours', 'Past day', 'Past 7 days', 'Past 30 days']);
    await page.click('.pop [data-preset="1d"]');
    assert.equal(await page.eval(`${q('.pop')} === null`), true);
    assert.equal(await page.eval(q('[data-st="win"] span').concat('.textContent')), 'Past day');
    const asked = await page.eval(`JSON.stringify(__asked)`).then(JSON.parse);
    assert.deepEqual(asked, []);
    assert.equal(await page.eval(`document.activeElement === ${q('[data-st="win"]')}`), true, 'focus returns to the button');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a custom window before the first event shows no steps from its start to its end', async () => {
  const data = seeded('full');
  const first = Math.min(...runsOf(data).map((r) => r.s));
  const from = first - 3 * 3600000;
  const to = first - 3600000;
  const page = await openData(data);
  try {
    await page.click('[data-st="win"]');
    await page.eval(`(() => {
      const set = (sel, v) => { const e = ${q('.pop')}.querySelector(sel); e.value = v; e.dispatchEvent(new Event('input', { bubbles: true })); };
      set('[data-from]', ${JSON.stringify(localInput(from))});
      set('[data-to]', ${JSON.stringify(localInput(to))});
    })()`);
    await page.click('.pop [data-apply]');
    const f = new Date(localInput(from)).getTime();
    const t = new Date(localInput(to)).getTime();
    assert.equal(await page.eval(q('.stempty span').concat('.textContent')), `No steps from ${monthDayTime(f)} to ${monthDayTime(t)}`);
    assert.equal(await page.eval(q('[data-st="win"] span').concat('.textContent')), `${monthDayTime(f)} – ${monthDayTime(t)}`);
    assert.equal(await page.eval(`${qa('.tile, .chart')}.length`), 0);
    assert.equal(await page.eval(`${q('[data-st="filter"]')} !== null && ${q('[data-st="win"]')} !== null`), true, 'the controls stay');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('Apply stays disabled until the range runs forward', async () => {
  const page = await openData(seeded('full'));
  try {
    await page.click('[data-st="win"]');
    await page.eval(`(() => { const e = ${q('.pop [data-to]')}; const f = ${q('.pop [data-from]')}; e.value = f.value; e.dispatchEvent(new Event('input', { bubbles: true })); })()`);
    assert.equal(await page.eval(q('.pop [data-apply]').concat('.disabled')), true);
  } finally {
    await page.close();
  }
});

test('an empty estate shows the empty state', async () => {
  const page = await openData(seeded('empty'));
  try {
    const data = seeded('empty').estate.meta;
    const now = Date.parse(data.now);
    assert.equal(await page.eval(q('.stempty span').concat('.textContent')), `No steps from ${monthDayTime(now - 7 * 86400000)} to ${monthDayTime(now)}`);
    assert.equal(await page.eval(`${qa('.tile')}.length`), 0);
  } finally {
    await page.close();
  }
});

test('a filter no run matches shows the empty state, and removing its chip brings the figures back', async () => {
  const page = await openData(seeded('full'));
  try {
    const before = await texts(page, '.tile .tv');
    await page.click('[data-st="filter"]');
    assert.deepEqual(await texts(page, '.pop h4'), ['Spec', 'Harness', 'Step']);
    await page.click('.pop [data-fk="h:antigravity"]');
    assert.equal(await page.eval(`${qa('.tile')}.length`), 0);
    assert.match(await page.eval(q('.stempty span').concat('.textContent')), /^No steps from /);
    assert.equal(await page.eval(`${qa('.stchips .chip.filt')}.map((c) => c.textContent.trim())`).then((x) => x.join()), 'Harnessantigravity');
    assert.equal(await page.eval(q('[data-st="filter"]').concat(`.classList.contains('on')`)), true);
    assert.equal(await page.eval(`document.activeElement === ${q('[data-st="filter"]')} || ${q('.pop')}.contains(document.activeElement)`), true);
    await page.click('.stchips [data-st="unset"]');
    assert.deepEqual(await texts(page, '.tile .tv'), before);
    assert.equal(await page.eval(q('[data-st="filter"]').concat(`.classList.contains('on')`)), false);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a spec, a harness and a step filter each narrow the figures', async () => {
  const data = seeded('full');
  const page = await openData(data);
  try {
    const all = await page.eval(`${qa('.tile .tv')}[2].textContent`);
    await page.click('[data-st="filter"]');
    await page.click('.pop [data-fk="k:review"]');
    const review = await page.eval(`${qa('.tile .tv')}[2].textContent`);
    assert.notEqual(review, all);
    assert.deepEqual(await texts(page, '.cols2 > div:last-child .chart:first-child .hb .hlab'), ['Review']);
    const specRows = `${qa('.chart')}.find((c) => c.querySelector('h3').textContent === 'By spec').querySelectorAll('tr.click').length`;
    assert.equal(await page.eval(specRows), 3);
    await page.click('.pop [data-fk="sp:S1"]');
    assert.equal(await page.eval(specRows), 1);
    await page.click('.pop [data-clear]');
    assert.equal(await page.eval(`${qa('.tile .tv')}[2].textContent`), all);
    assert.equal(await page.eval(`${qa('.chip.filt')}.length`), 0);
  } finally {
    await page.close();
  }
});

test('a row opens its item with Enter, and a click opens it too', async () => {
  const page = await openData(seeded('full'));
  try {
    const id = await page.eval(`${q('.cbody .hb[data-act="open"]')}.getAttribute('data-id')`);
    await page.eval(`${q('.cbody .hb[data-act="open"]')}.focus()`);
    await page.key('Enter');
    assert.equal(await page.eval(`route.item`), id);
    await page.eval(`go({ item: null })`);
    await page.click('.tbl tr.click');
    assert.equal(await page.eval(`route.item`), await page.eval(`${q('.tbl tr.click')}.getAttribute('data-id')`));
  } finally {
    await page.close();
  }
});

test('the controls sit on one 32px row with 8px between them and 16px above the tiles, at every width', async () => {
  for (const width of [1440, 768, 375]) {
    const page = await openData(seeded('full'), { width });
    try {
      const m = await page.eval(`(() => {
        const r = (s) => JSON.parse(JSON.stringify(document.querySelector(s).getBoundingClientRect()));
        const bar = r('.toolbar'); const win = r('[data-st="win"]'); const f = r('[data-st="filter"]'); const g = r('.grid12');
        return { bar, win, f, gap: g.top - bar.bottom, page: [document.documentElement.scrollWidth, innerWidth], tiles: ${qa('.tile')}.map((t) => Math.round(t.getBoundingClientRect().width)) };
      })()`);
      assert.equal(m.bar.height, 32, `${width}`);
      assert.equal(m.win.height, 32, `${width}`);
      assert.equal(Math.round(m.f.left - m.win.right), 8, `${width}`);
      assert.equal(m.gap, 16, `${width}`);
      assert.ok(m.page[0] <= m.page[1], `${width}: no sideways page scroll`);
      assert.ok(m.tiles.every((w) => w === m.tiles[0]), `${width}: tiles share one width`);
      assert.deepEqual(page.errors, []);
    } finally {
      await page.close();
    }
  }
});

test('chips that do not fit give way to +N and a chip in its card removes its filter', async () => {
  const page = await openData(seeded('full'), { width: 375 });
  try {
    await page.eval(`(() => { for (const k of ['h:antigravity', 'h:codex', 'h:cursor', 'h:kiro', 'k:fix', 'sp:S1']) ST.f[k] = true; draw(); })()`);
    const shown = await page.eval(`${qa('.stchips > .chip.filt')}.length`);
    assert.ok(shown < 6, 'some chips are cut');
    assert.equal(await page.eval(q('.stchips > .chip.more').concat('.textContent')), `+${6 - shown}`);
    await page.click('.stchips > .chip.more');
    await page.click('.pop .chiplist [data-st="unset"]');
    assert.equal(await page.eval(`Object.values(ST.f).filter(Boolean).length`), 5);
  } finally {
    await page.close();
  }
});

test('the view holds no text but figures, data names and the labels the prototype draws', async () => {
  const data = seeded('full');
  const page = await openData(data);
  try {
    const known = new Set(['Landed', 'Lead time', 'Agent time', 'Parallelism', 'First-pass review', 'Waiting on you', 'Agent time per day', 'Lead time per task', 'By spec', 'By harness', 'Where agent time goes', 'Landed per day', 'Longest waits', 'By tier', 'Waiting', 'Implement', 'Review', 'Fix', 'Merge', 'Harness', 'Tiers', 'Models', 'Steps', 'Landed', 'Waves', 'light', 'standard', 'strong', 'Past 7 days', '—']);
    Object.values(data.estate.nodes).forEach((n) => known.add(n.id));
    data.estate.decisions.forEach((d) => known.add(d.slug));
    data.estate.runs.forEach((r) => { known.add(r.harness); known.add(r.model); });
    const words = await page.eval(`${qa('.statspage :is(.tl, .chart h3, .lg span, th, .hlab, .mono.trunc, .spname, .tbl td:nth-child(3), .tbl td:last-child, .tv)')}.map((e) => e.textContent.trim()).filter(Boolean)`);
    assert.ok(words.length > 40);
    const figure = /^(\d+|\d+ \/ \d+|\d+ of \d+|\d+ open|\d+(\.\d)?×|(\d+d )?(\d+h )?\d+[smh]( \d+[ms])?|\d+–\d+)$/;
    for (const w of words.flatMap((x) => (known.has(x) ? [x] : x.split(', ')))) {
      const head = w.replace(/(Implement|Review|Fix|Merge|Waiting)+$/, '');
      assert.ok(known.has(w) || known.has(head) || figure.test(w) || /^\d+d \d+h$/.test(w) || /^\d+h \d\dm$/.test(w), w);
    }
  } finally {
    await page.close();
  }
});
