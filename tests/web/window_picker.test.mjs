process.env.TZ = 'Europe/Lisbon';

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { loadPage, servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const data = seeded('full');
const MIN = 60000;

async function open(view) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  const opened = await openPage({ html: page, path: `/#/${view}`, width: 1440, height: 900 });
  await waitFor(() => opened.eval(`!!document.querySelector(${JSON.stringify(view === 'stats' ? '.statspage' : '[data-act="win"]')})`), `the ${view} view`);
  return opened;
}

const TRIGGER = { stats: '[data-st="win"]', timeline: '[data-act="win"]' };
const STATE = { stats: 'ST', timeline: 'TL' };
const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;

async function withPicker(view, fn) {
  const page = await open(view);
  try {
    await page.click(TRIGGER[view]);
    await fn(page);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
}

const typeRange = (page, value) =>
  page.eval(`(() => { const e = ${q('.pop [data-range]')}; e.value = ${JSON.stringify(value)}; e.dispatchEvent(new Event('input', { bubbles: true })); })()`);
const field = (page) => page.eval(`${q('.pop [data-range]')}.value`);
const shaded = (page) => page.eval(`${qa('.pop .day.in')}.map((d) => Number(d.dataset.day))`);
const day = (page, month, nth) =>
  page.eval(`Number(${qa(`.pop .month:nth-child(${month}) .day:not(.out)`)}[${nth}].dataset.day)`);
const clickDay = (page, t) => page.click(`.pop .day:not(.out)[data-day="${t}"]`);
const stateOf = (page, view) => page.eval(`JSON.stringify(${STATE[view]}.win)`).then(JSON.parse);
const label = (page, view) => page.eval(`${q(`${TRIGGER[view]} span`)}.textContent.trim()`);

test('the popover holds the presets, then two months from Monday, then a labelled Range field with no placeholder, then Apply', async () => {
  await withPicker('stats', async (page) => {
    const order = await page.eval(`(() => {
      const pop = ${q('.pop')};
      const at = (sel) => [...pop.querySelectorAll('*')].indexOf(pop.querySelector(sel));
      return [at('.preset'), at('.cals'), at('input[data-range]'), at('[data-apply]')];
    })()`);
    assert.deepEqual(order, [...order].sort((a, b) => a - b));
    assert.ok(order.every((n) => n >= 0));
    assert.equal(await page.eval(`${qa('.pop .preset')}.length`), 5);
    assert.equal(await page.eval(`${qa('.pop .month')}.length`), 2);
    assert.deepEqual(await page.eval(`${qa('.pop .month:first-child .wk span')}.map((s) => s.textContent)`), ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su']);
    const firstWeekday = await page.eval(`new Date(Number(${q('.pop .month:first-child .days .day').concat('.dataset.day')})).getDay()`);
    assert.equal(firstWeekday, 1, 'a week starts on Monday');
    assert.equal(await page.eval(`${q('.pop label.fld span')}.textContent`), 'Range');
    assert.equal(await page.eval(`${q('.pop input[data-range]')}.labels[0].textContent.trim()`), 'Range');
    assert.equal(await page.eval(`${q('.pop input[data-range]')}.hasAttribute('placeholder')`), false);
    assert.equal(await page.eval(`${qa('input[type=datetime-local]')}.length`), 0);
    assert.equal(await page.eval(`typeof localInput`), 'undefined');
  });
});

test('two clicks on the calendar write the range into the field with an inclusive end, hovering shades the span and a reversed pair swaps', async () => {
  await withPicker('stats', async (page) => {
    const a = await day(page, 1, 3);
    const b = await day(page, 1, 9);
    const text = (t) => page.eval(`calText(${t}, store.now())`);
    await clickDay(page, a);
    assert.equal(await field(page), await text(a));
    await page.eval(`${q(`.pop .day:not(.out)[data-day="${b}"]`)}.dispatchEvent(new Event('mouseover', { bubbles: true }))`);
    assert.deepEqual(await shaded(page), await page.eval(`(() => { const out = []; for (let t = ${a}; t <= ${b}; t = calAdd(t, 1)) out.push(t); return out; })()`));
    await clickDay(page, b);
    assert.equal(await field(page), `${await text(a)} - ${await text(b)}`);
    assert.equal(await page.eval(`parseWindow(${q('.pop [data-range]')}.value, store.now()).to`), await page.eval(`calAdd(${b}, 1)`), 'the end day is inclusive');
    await clickDay(page, b);
    await clickDay(page, a);
    assert.equal(await field(page), `${await text(a)} - ${await text(b)}`, 'a second click before the start swaps them');
    await clickDay(page, a);
    await clickDay(page, a);
    assert.equal(await field(page), await text(a), 'the same day twice is that day');
    assert.equal(await page.eval(`${q('.pop [data-apply]')}.disabled`), false);
  });
});

test('a day outside the current year carries its year in the field', async () => {
  const page = await open('stats');
  try {
    await page.click(TRIGGER.stats);
    const text = await page.eval(`(() => {
      const year = new Date(store.now()).getFullYear();
      return [calText(new Date(year - 1, 11, 30).getTime(), store.now()), calText(new Date(year, 0, 2).getTime(), store.now()), year];
    })()`);
    assert.deepEqual(text.slice(0, 2), [`Dec 30 ${text[2] - 1}`, 'Jan 2']);
  } finally {
    await page.close();
  }
});

test('arrow keys move between days and Enter selects the focused one', async () => {
  await withPicker('stats', async (page) => {
    const start = await day(page, 1, 10);
    await page.eval(`${q(`.pop .day:not(.out)[data-day="${start}"]`)}.focus()`);
    const focused = () => page.eval(`Number(document.activeElement.dataset.day)`);
    await page.key('ArrowRight');
    assert.equal(await focused(), await page.eval(`calAdd(${start}, 1)`));
    await page.key('ArrowDown');
    assert.equal(await focused(), await page.eval(`calAdd(${start}, 8)`));
    await page.key('ArrowLeft');
    await page.key('ArrowUp');
    assert.equal(await focused(), start);
    await page.key('Enter');
    assert.equal(await field(page), await page.eval(`calText(${start}, store.now())`));
  });
});

test('a readable string shades its days, an unreadable one marks the field invalid and disables Apply, and a readable one clears both', async () => {
  await withPicker('stats', async (page) => {
    await typeRange(page, 'past 3 hours');
    assert.equal(await page.eval(`${q('.pop [data-range]')}.getAttribute('aria-invalid')`), null);
    assert.equal(await page.eval(`${q('.pop [data-apply]')}.disabled`), false);
    assert.deepEqual(await shaded(page), [await page.eval(`calDay(store.now())`)]);
    await typeRange(page, 'not a window');
    assert.equal(await page.eval(`${q('.pop [data-range]')}.getAttribute('aria-invalid')`), 'true');
    assert.equal(await page.eval(`${q('.pop [data-apply]')}.disabled`), true);
    assert.deepEqual(await shaded(page), []);
    const a = await day(page, 1, 4);
    const b = await day(page, 1, 6);
    await typeRange(page, `${await page.eval(`calText(${a}, store.now())`)} - ${await page.eval(`calText(${b}, store.now())`)}`);
    assert.equal(await page.eval(`${q('.pop [data-range]')}.getAttribute('aria-invalid')`), null);
    assert.equal(await page.eval(`${q('.pop [data-apply]')}.disabled`), false);
    assert.deepEqual(await shaded(page), await page.eval(`[${a}, calAdd(${a}, 1), calAdd(${a}, 2)]`));
  });
});

for (const view of ['stats', 'timeline']) {
  test(`${view}: Apply and Enter store a preset string as the preset and any other string as a custom window, and the trigger names it`, async () => {
    const page = await open(view);
    try {
      await page.click(TRIGGER[view]);
      await typeRange(page, '4h');
      await page.click('.pop [data-apply]');
      assert.deepEqual(await stateOf(page, view), { p: '4h' });
      assert.equal(await label(page, view), 'Past 4 hours');
      assert.equal(await page.eval(`${qa('.pop')}.length`), 0);

      await page.click(TRIGGER[view]);
      await typeRange(page, 'past 3 hours');
      await page.key('Enter');
      const now = await page.eval('store.now()');
      assert.deepEqual(await stateOf(page, view), { p: 'custom', text: 'past 3 hours', from: now - 3 * 60 * MIN, to: now, live: true });
      assert.equal(await label(page, view), 'Past 3 hours');
      assert.equal(await page.eval(`${qa('.pop')}.length`), 0);

      await page.click(TRIGGER[view]);
      const a = await day(page, 1, 4);
      const b = await day(page, 1, 6);
      await clickDay(page, a);
      await clickDay(page, b);
      await page.click('.pop [data-apply]');
      const win = await stateOf(page, view);
      assert.deepEqual([win.p, win.live, win.from, win.to], ['custom', false, a, await page.eval(`calAdd(${b}, 1)`)]);
      assert.equal(await label(page, view), await page.eval(`pnDT(${win.from}) + ' – ' + pnDT(${win.to})`));
    } finally {
      await page.close();
    }
  });
}

test('the Timeline asks the server for a live custom window with no end, once, and for a fixed one with its end', async () => {
  const page = await open('timeline');
  try {
    await page.eval(`globalThis.log = []; const s = store.setWindow; store.setWindow = (n, w) => { log.push([n, w]); return s(n, w); }; 0`);
    await page.click(TRIGGER.timeline);
    await typeRange(page, 'past 3 hours');
    await page.click('.pop [data-apply]');
    const asked = () => page.eval('JSON.stringify(log)').then(JSON.parse);
    assert.equal((await asked()).length, 1);
    assert.equal((await asked())[0][1].to, null);
    await page.eval('draw()');
    await page.eval('draw()');
    assert.equal((await asked()).length, 1, 'a redraw keeps the asked window');
    await page.click('[data-act="filter"]');
    await page.eval(`(() => { const b = ${q('[data-fk^="sp:"]')}; b.checked = true; b.dispatchEvent(new Event('change', { bubbles: true })); })()`);
    assert.equal((await asked()).length, 2, 'a changed spec asks again');
    assert.equal((await asked())[1][1].to, null);

    await page.eval('closePop()');
    await page.click(TRIGGER.timeline);
    const a = await day(page, 1, 4);
    await clickDay(page, a);
    await clickDay(page, a);
    await page.click('.pop [data-apply]');
    const last = (await asked()).at(-1)[1];
    assert.equal(last.to, await page.eval(`new Date(calAdd(${a}, 1)).toISOString()`));
    assert.equal(last.from, await page.eval(`new Date(${a}).toISOString()`));
  } finally {
    await page.close();
  }
});

const NOW = '2026-01-01T00:00:00+00:00';
const emptyEstate = () => ({ meta: { estate: 'e', now: NOW, hash: 'h0', specs: ['S1'], wave: 1, total: 1 }, nodes: {}, runs: [], decisions: [] });
const snapshot = { type: 'snapshot', re: 1, hash: 'h0', estate: emptyEstate(), windows: { timeline: { events: [], total: 0 } }, bodies: {} };

function live(view) {
  const clock = { t: Date.parse('2026-06-01T12:00:00Z') };
  const intervals = [];
  const page = loadPage({
    url: `/${view}`,
    beforeScripts(w) {
      w.Date = class extends Date {
        static now() {
          return clock.t;
        }
      };
      w.setInterval = (fn, ms) => intervals.push({ fn, ms });
    },
  });
  page.run('globalThis.drawn = []; renderNow = renderStats = renderTimeline = () => { drawn.push(store.now()); };');
  page.socket.open();
  page.socket.message(snapshot);
  page.run('drawn.length = 0');
  return { page, clock, ticks: () => intervals.filter((i) => i.ms === 60000) };
}

for (const [view, range] of [['stats', 'stRange'], ['timeline', 'tlRange']]) {
  test(`the ${view} view re-reads a live custom window at the minute redraw and leaves a fixed one`, () => {
    const { page, clock, ticks } = live(view);
    const win = STATE[view];
    const end = () => page.run(`${range}()[1]`);
    const start = page.run('store.now()');
    page.run(`${win}.win = { p: 'custom', text: 'past 3 hours', from: ${start - 180 * MIN}, to: ${start}, live: true }`);
    clock.t += 10 * MIN;
    ticks().forEach((i) => i.fn());
    assert.equal(end(), start + 10 * MIN);
    assert.equal(page.run(`${range}()[0]`), start + 10 * MIN - 180 * MIN);
    assert.equal(page.run('drawn.length'), 1);

    page.run(`${win}.win = { p: 'custom', text: 'Mar 4 - Mar 5', from: 1000, to: 5000, live: false }`);
    page.run('drawn.length = 0');
    clock.t += 10 * MIN;
    ticks().forEach((i) => i.fn());
    assert.deepEqual([...page.run(`${range}()`)], [1000, 5000]);
    assert.equal(page.run('drawn.length'), 0);
  });
}

test('a live custom window ticks only the view that shows it', () => {
  const { page, ticks } = live('stats');
  page.run("ST.win = { p: 'custom', text: 'Mar 4 - Mar 5', from: 1000, to: 5000, live: false }");
  page.run("TL.win = { p: 'custom', text: 'past 3 hours', from: 1000, to: 5000, live: true }");
  ticks().forEach((i) => i.fn());
  assert.equal(page.run('drawn.length'), 0);
});

test('previous and next month keep keyboard focus on the button pressed', async () => {
  await withPicker('stats', async (page) => {
    const nav = (n) => page.eval(`${q(`.pop [data-cal="${n}"]`)}.focus()`);
    const active = () => page.eval(`document.activeElement.getAttribute('data-cal')`);
    await nav(1);
    await page.key('Enter');
    assert.equal(await active(), '1');
    await nav(-1);
    await page.key('Enter');
    assert.equal(await active(), '-1');
  });
});
