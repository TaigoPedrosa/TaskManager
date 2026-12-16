import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded, withLandedRuns } from './seeded.mjs';
import { landingEstate } from './landing_estate.mjs';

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
    return [['implement', 0, 2, 'complete'], ['review', 2, 3, 'approve'], ['merge', 3, 4, 'merged']].map(([step, a, b, outcome]) => ({
      id: `r${i}${step[0]}`, node: t.id, step, round: 1, start: new Date(day + a * H).toISOString(), end: new Date(day + b * H).toISOString(),
      outcome, agent: 'a', model: 'sonnet', route: 'standard', tier: 'standard', harness: 'claude-code', wave: 1, start_ev: `s${i}${step[0]}`, end_ev: `e${i}${step[0]}`,
    }));
  }).sort((x, y) => Date.parse(x.start) - Date.parse(y.start) || (x.id < y.id ? -1 : 1));
  return data;
}

const runsOf = (data) => data.estate.runs.map((r) => ({ ...r, s: Date.parse(r.start), e: r.end ? Date.parse(r.end) : null }));
const labels = (page) => page.eval(`${qa('.tile .tl')}.map((e) => [...e.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join(''))`);

test('the default state shows eight tiles with the fixture figures and a window of the past 7 days', async () => {
  const data = seeded('full');
  const now = Date.parse(data.estate.meta.now);
  const runs = runsOf(data);
  const landed = runs.filter((r) => r.step === 'merge' && r.outcome === 'merged').length;
  const ended = data.estate.merges.filter((l) => l.ended_at && Date.parse(l.ended_at) >= now - 7 * 86400000);
  const firstPass = runs.filter((r) => r.step === 'review' && r.round === 1 && r.e);
  const open = data.estate.decisions.filter((d) => d.state === 'open').length;
  const page = await openData(data);
  try {
    assert.deepEqual(await labels(page), ['Merged', 'Lead time', 'Merge time', 'Merges', 'Agent time', 'Parallelism', 'First-pass review', 'Waiting on you']);
    const values = await texts(page, '.tile .tv');
    assert.equal(values[0], String(landed));
    assert.equal(values[3], `${ended.filter((l) => l.state === 'succeeded').length} of ${ended.length}`);
    assert.equal(values[6], `${firstPass.filter((r) => r.outcome === 'approve').length} of ${firstPass.length}`);
    assert.equal(values[7], `${open} open`);
    assert.ok(landed > 0 && ended.length > 0 && firstPass.length > 1 && open > 0);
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
  const phases = data.estate.merges.flatMap((l) => l.phases.map((p) => ({ node: l.node, s: Date.parse(p.started_at), e: p.ended_at ? Date.parse(p.ended_at) : l.state === 'running' ? now : Date.parse(p.started_at) })));
  const span = (r) => Math.max(0, Math.min(r.e ?? now, now) - r.s);
  const inside = (r) => phases.filter((p) => p.node === r.node).reduce((a, p) => a + Math.max(0, Math.min(r.e ?? now, p.e) - Math.max(r.s, p.s)), 0);
  const sum = runsOf(data).reduce((a, r) => a + span(r) - inside(r), 0);
  assert.ok(runsOf(data).some((r) => inside(r) > 0), 'a landing phase sits inside a run');
  const page = await openData(data);
  try {
    const shown = await page.eval(`${qa('.tile .tv')}[4].textContent`);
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
    assert.equal(m.tileTop, 2, 'eight tiles on two rows');
    assert.deepEqual(m.cols, [6, 4]);
    assert.equal(await page.eval(`getComputedStyle(${q('.cols2')}).alignItems`), 'start');
    assert.deepEqual(await page.eval(`${qa('.cols2 > div:first-child .chart h3')}.map((h) => h.firstChild.textContent)`), ['Agent time per day', 'Lead time', 'Slowest merges', 'Slowest checks', 'By spec', 'By harness']);
    assert.deepEqual(await page.eval(`${qa('.cols2 > div:last-child .chart h3')}.map((h) => h.firstChild.textContent)`), ['Where agent time goes', 'Merged per day', 'Longest waits', 'By tier']);
  } finally {
    await page.close();
  }
});

test('the overflow variant scrolls the lead list inside itself and keeps the page from scrolling sideways', async () => {
  const data = withLandedRuns(seeded('overflow'), 22);
  const landed = new Set(data.estate.runs.filter((r) => r.step === 'merge' && r.outcome === 'merged').map((r) => r.node));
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
    assert.equal(await page.eval(`${chart('Merged per day')}.querySelectorAll('.vb .c').length`), 14);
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
  const data = structuredClone(seeded('full'));
  data.estate.merges = [];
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
    const all = await page.eval(`${qa('.tile .tv')}[4].textContent`);
    await page.click('[data-st="filter"]');
    await page.click('.pop [data-fk="k:review"]');
    const review = await page.eval(`${qa('.tile .tv')}[4].textContent`);
    assert.notEqual(review, all);
    assert.deepEqual(await texts(page, '.cols2 > div:last-child .chart:first-child .hb .hlab'), ['Review']);
    const specRows = `${qa('.chart')}.find((c) => c.querySelector('h3').textContent === 'By spec').querySelectorAll('tr.click').length`;
    assert.equal(await page.eval(specRows), 4);
    await page.click('.pop [data-fk="sp:S1"]');
    assert.equal(await page.eval(specRows), 1);
    await page.click('.pop [data-clear]');
    assert.equal(await page.eval(`${qa('.tile .tv')}[4].textContent`), all);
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
  const page = await openData(seeded('full'), { width: 1440 });
  try {
    for (const width of [1440, 768, 375]) {
      await page.resize(width, 900);
      await page.eval('new Promise((r) => requestAnimationFrame(() => r()))');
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
    }
  } finally {
    await page.close();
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
    const known = new Set(['Merged', 'Lead time', 'Merge time', 'Merges', 'Slowest merges', 'Slowest checks', 'Tasks', 'Plans', 'Specs', 'Merge job', 'Merge tree', 'Gate', 'Checks', 'Verify', 'Push', 'Check', 'Node', 'Max', 'Runs', 'Fails', 'Agent time', 'Parallelism', 'First-pass review', 'Waiting on you', 'Agent time per day', 'By spec', 'By harness', 'Where agent time goes', 'Merged per day', 'Longest waits', 'By tier', 'Waiting', 'Implement', 'Review', 'Fix', 'Merge', 'Harness', 'Tiers', 'Models', 'Steps', 'Waves', 'light', 'standard', 'strong', 'Past 7 days', '—']);
    Object.values(data.estate.nodes).forEach((n) => known.add(n.id));
    data.estate.decisions.forEach((d) => known.add(d.slug));
    data.estate.runs.forEach((r) => { known.add(r.harness); known.add(r.model); });
    data.estate.merges.forEach((l) => l.rows.forEach((w) => known.add(w.label)));
    const words = await page.eval(`${qa('.statspage :is(.chart h3, .lg span, th, .hlab, .mono.trunc, .spname, .tbl td:nth-child(3), .tbl td:last-child, .tv, .seg button)')}.map((e) => e.textContent.trim()).filter(Boolean)`).then(async (w) => [...(await labels(page)), ...w]);
    assert.ok(words.length > 40);
    const figure = /^(\d+|\d+ \/ \d+|\d+ of \d+|\d+ open|\d+(\.\d)?×|(\d+d )?(\d+h )?\d+[smh]( \d+[ms])?|\d+–\d+)$/;
    for (const w of words.flatMap((x) => (known.has(x) ? [x] : x.split(', ')))) {
      const head = w.replace(/(Implement|Review|Fix|Merge tree|Merge job|Merge|Waiting|Tasks|Gate|Checks|Verify|Push)+$/, '');
      assert.ok(known.has(w) || known.has(head) || figure.test(w) || /^\d+d \d+h$/.test(w) || /^\d+h \d\dm$/.test(w), w);
    }
  } finally {
    await page.close();
  }
});

const chartOf = (title) => `${qa('.chart')}.find((c) => c.querySelector('h3').firstChild.textContent === ${JSON.stringify(title)})`;
const tile = (page, label) => page.eval(`(() => { const t = ${qa('.tile')}.find((e) => [...e.querySelector('.tl').childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join('') === ${JSON.stringify(label)}); return { v: t.querySelector('.tv').textContent, t2: t.querySelector('.t2')?.textContent ?? null, g: t.querySelector('.tg').children.length }; })()`);

test('the default landing state draws the landing tiles, a landing bar per day and the two landing charts', async () => {
  const data = landingEstate('default');
  const page = await openData(data);
  try {
    assert.deepEqual(await tile(page, 'Merge time'), { v: '5m 20s', t2: 'gate 3m 25s', g: 1 });
    assert.deepEqual(await page.eval(`${qa('.statspage .tile')}.map((t) => Math.round(t.getBoundingClientRect().height))`), Array(8).fill(124));
    const landings = await tile(page, 'Merges');
    assert.equal(landings.v, '5 of 7');
    assert.equal(landings.t2.trim(), '1');
    assert.equal(await page.eval(`${qa('.tile .tg i[data-tip]')}.length`), 7);
    assert.equal(await tile(page, 'Merged').then((t) => t.v), String(data.estate.runs.filter((r) => r.outcome === 'merged').length));
    assert.ok(await page.eval(`${qa('.vb.pair .c > i.ld')}.length`) > 0, 'a landing bar sits beside the agent stack');
    assert.deepEqual(await page.eval(`['--s-merge-job', '--s-tasks', '--p-start', '--p-gate', '--p-push', '--p-verify'].map((v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim())`), ['#4A5D73', '#7890C6', '#8496AC', '#1F2C3B', '#5C7088', '#34465B']);
    assert.equal(await page.eval(`getComputedStyle(${q('.vb.pair .c > i.ld')}).backgroundColor`), 'rgb(74, 93, 115)');
    assert.deepEqual(await page.eval(`${chartOf('Agent time per day')}.querySelector('.lg').textContent`), 'ImplementReviewMergeMerge job');

    assert.equal(await page.eval(`${chartOf('Slowest merges')}.querySelectorAll('.hb').length`), 8);
    const order = await page.eval(`[...${chartOf('Slowest merges')}.querySelectorAll('.hb')].map((r) => [r.dataset.id, r.querySelector('.v').textContent, r.querySelector('.ic').dataset.tip])`);
    assert.deepEqual(order.slice(-2).map((r) => r[1]), ['3m 20s', '3m 20s']);
    assert.deepEqual(order.slice(-2).map((r) => r[2]).sort(), ['expired', 'parked']);
    assert.ok(order.some((r) => r[2] === 'parked') && order.some((r) => r[2] === 'own defect') && order.some((r) => r[2] === 'expired'));
    assert.equal(order[0][1], '5m 20s');
    assert.equal(await page.eval(`${chartOf('Slowest merges')}.querySelector('.lg').textContent`), 'Merge treeChecksMerge');

    const checks = await page.eval(`[...${chartOf('Slowest checks')}.querySelectorAll('tr.click')].map((r) => [...r.children].map((c) => c.textContent.trim()))`);
    assert.equal(checks.length, 5);
    assert.ok(checks.every((c) => c[0] === 'test_command uv run pytest' && c[2] === '58s'));
    assert.deepEqual(checks.find((c) => c[1] === 'S2-P-t').slice(3), ['2', '1']);
    assert.equal(checks.filter((c) => c[4] === '0').length, 4);
    await page.click('.chart .hb[data-act="open"][data-id="S1-P1-landed"]');
    assert.equal(await page.eval('route.item'), 'S1-P1-landed');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('the empty landing state draws a dash in each landing tile and chart', async () => {
  const page = await openData(landingEstate('empty'));
  try {
    assert.equal((await tile(page, 'Merge time')).v, '—');
    assert.deepEqual(await tile(page, 'Merges'), { v: '—', t2: null, g: 1 });
    assert.equal(await page.eval(`${chartOf('Slowest merges')}.querySelector('.cbody').textContent`), '—');
    assert.equal(await page.eval(`${chartOf('Slowest checks')}.querySelector('.cbody').textContent`), '—');
    assert.equal(await page.eval(`${qa('.vb.pair .c > i.ld')}.length`), 0);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a parked landing alone shows apart from the Landings denominator and as a row of the slowest landings', async () => {
  const page = await openData(landingEstate('parked'));
  try {
    const landings = await tile(page, 'Merges');
    assert.equal(landings.v, '—');
    assert.equal(landings.t2.trim(), '1');
    assert.equal(await page.eval(`${qa('.tile .tg i[data-tip]')}.length`), 0);
    assert.deepEqual(await page.eval(`[...${chartOf('Slowest merges')}.querySelectorAll('.hb')].map((r) => [r.dataset.id, r.querySelector('.ic').dataset.tip])`), [['S1-P1-merging', 'parked']]);
    assert.equal((await tile(page, 'Merge time')).v, '—');
  } finally {
    await page.close();
  }
});

test('the Lead time tile holds one kind at a time and the chart lists every kind with its icon', async () => {
  const data = landingEstate('default');
  const page = await openData(data);
  try {
    const F = await page.eval(`(() => { const [from, to] = stRange(store.estate); const F = figures({ from, to }, {}, store.estate); return JSON.parse(JSON.stringify({ lead: F.lead, med: ['task', 'plan', 'spec'].map((k) => F.medOf(k)) })); })()`);
    assert.deepEqual(F.lead.map((x) => x.kind).sort(), ['plan', 'spec', 'task', 'task', 'task']);
    const seg = await page.eval(`${qa('.tile .seg button')}.map((b) => [b.textContent, b.getAttribute('aria-checked')])`);
    assert.deepEqual(seg, [['Tasks', 'true'], ['Plans', 'false'], ['Specs', 'false']]);
    const val = (kind) => page.eval(`pnDur(${F.med[['task', 'plan', 'spec'].indexOf(kind)]})`);
    assert.equal((await tile(page, 'Lead time')).v, await val('task'));
    await page.click('.tile .seg button[data-k="plan"]');
    assert.equal((await tile(page, 'Lead time')).v, await val('plan'));
    assert.deepEqual(await page.eval(`${qa('.tile .seg button')}.map((b) => b.getAttribute('aria-checked'))`), ['false', 'true', 'false']);
    await page.click('.tile .seg button[data-k="spec"]');
    assert.equal((await tile(page, 'Lead time')).v, await val('spec'));
    const rows = await page.eval(`[...${chartOf('Lead time')}.querySelectorAll('.hb')].map((r) => [r.dataset.id, r.querySelector('.ic').dataset.tip])`);
    assert.deepEqual(rows.map((r) => r[1]).sort(), ['Plans', 'Specs', 'Tasks', 'Tasks', 'Tasks']);
    const icons = await page.eval(`[...${chartOf('Lead time')}.querySelectorAll('.hb .ic')].map((e) => [e.dataset.tip, e.querySelector('svg').innerHTML === (() => { const t = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); t.innerHTML = window.ICONS[{ Tasks: 'box', Plans: 'list-tree', Specs: 'file-text' }[e.dataset.tip]]; return t.innerHTML; })()])`);
    assert.ok(icons.length === 5 && icons.every((x) => x[1]), 'each row draws its kind icon');
    assert.equal(await page.eval(`${chartOf('Lead time')}.querySelector('.lg').textContent`), 'ImplementReviewMergeTasksMerge jobWaiting');
    const specRow = await page.eval(`[...${chartOf('By spec')}.querySelectorAll('tr.click')].map((r) => [r.dataset.id, r.children[4].textContent])`);
    const taskMed = await page.eval(`(() => { const F = figures({ from: stRange(store.estate)[0], to: stRange(store.estate)[1] }, {}, store.estate); return JSON.parse(JSON.stringify(['S1', 'S2'].map((s) => mdlMedian(F.lead.filter((x) => x.kind === 'task' && specOf(x.id) === s).map((x) => x.v))))); })()`);
    assert.deepEqual(specRow.filter((r) => r[0] === 'S1' || r[0] === 'S2').map((r) => r[1]), await Promise.all(taskMed.map((v) => (v === null ? '—' : page.eval(`pnDur(${v})`)))));
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a window with no run and a parked landing draws the page for the landing', async () => {
  const data = landingEstate('parked');
  data.estate.runs = [];
  const page = await openData(data);
  try {
    assert.equal(await page.eval(`${qa('.stempty')}.length`), 0);
    assert.equal((await tile(page, 'Merges')).t2.trim(), '1');
    assert.deepEqual(await page.eval(`[...${chartOf('Slowest merges')}.querySelectorAll('.hb')].map((r) => r.dataset.id)`), ['S1-P1-merging']);
  } finally {
    await page.close();
  }
});

test('By spec draws each spec with its own end state icon', async () => {
  const page = await openData(seeded('full'));
  try {
    const drawn = (name) => page.eval(`(() => { const t = document.createElement('div'); t.innerHTML = I(${JSON.stringify(name)}); return t.querySelector('svg').innerHTML; })()`);
    const icon = (id) => page.eval(`${chartOf('By spec')}.querySelector('tr.click[data-id="${id}"] .spname svg').innerHTML`);
    const live = await drawn(await page.eval(`STATE_ICON[nodeState(store.estate.nodes.S1)]`));
    assert.equal(await icon('OLD'), await drawn('circle-x'));
    assert.equal(await icon('FIN'), await drawn('circle-check'));
    assert.equal(await icon('S1'), live);
  } finally {
    await page.close();
  }
});
