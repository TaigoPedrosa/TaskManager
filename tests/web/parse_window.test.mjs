process.env.TZ = 'Europe/Lisbon';

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './dom.mjs';

const page = loadPage({ url: '/stats' });
const local = (...a) => new Date(...a).getTime();
// Wednesday 2026-04-15 10:00 local.
const NOW = local(2026, 3, 15, 10, 0);

const parse = (text, now = NOW) => {
  const out = page.run(`JSON.stringify(parseWindow(${JSON.stringify(text)}, ${now}))`);
  return JSON.parse(out);
};
const pn = (t) => page.run(`pnDT(${t})`);
const span = (w) => [w.from, w.to];

test('relative strings read back from now on the local clock, live, with their label', () => {
  const cases = [
    ['15m', NOW - 15 * 60000, 'Past 15 minutes'],
    ['past 3 hours', NOW - 3 * 3600000, 'Past 3 hours'],
    ['past hour', NOW - 3600000, 'Past hour'],
    ['last 2 weeks', local(2026, 3, 1, 10, 0), 'Past 2 weeks'],
    ['1mo', local(2026, 2, 15, 10, 0), 'Past month'],
  ];
  for (const [text, from, label] of cases) {
    const w = parse(text);
    assert.deepEqual([w.from, w.to, w.live, w.label], [from, NOW, true, label], text);
  }
});

test('a relative string equal to a preset returns its key and any other has none', () => {
  assert.deepEqual(['1h', 'past hour', '7d', 'past 7 days', '30d'].map((t) => parse(t).preset), ['1h', '1h', '7d', '7d', '30d']);
  assert.equal(parse('past 3 hours').preset, null);
  assert.equal(parse('1mo').preset, null);
});

test('named periods run from Monday and split into live and whole ones', () => {
  const today = parse('today');
  assert.deepEqual([...span(today), today.live, today.label], [local(2026, 3, 15), NOW, true, 'Today']);
  const week = parse('this week');
  assert.deepEqual([...span(week), week.live, week.label], [local(2026, 3, 13), NOW, true, 'This week']);
  const month = parse('this month');
  assert.deepEqual([...span(month), month.live], [local(2026, 3, 1), NOW, true]);
  const yesterday = parse('yesterday');
  assert.deepEqual([...span(yesterday), yesterday.live], [local(2026, 3, 14), local(2026, 3, 15), false]);
  const lastWeek = parse('last week');
  assert.deepEqual([...span(lastWeek), lastWeek.live], [local(2026, 3, 6), local(2026, 3, 13), false]);
  const lastMonth = parse('last month');
  assert.deepEqual([...span(lastMonth), lastMonth.live, lastMonth.label], [local(2026, 2, 1), local(2026, 3, 1), false, 'Last month']);
});

test('absolute ranges end at 24:00 of a day given without a time and are never live', () => {
  const cases = [
    ['2026-03-04 - 2026-03-06', local(2026, 2, 4), local(2026, 2, 7)],
    ['Mar 4 10:00 to 14:30', local(2026, 2, 4, 10), local(2026, 2, 4, 14, 30)],
    ['Dec 30 2025 – Jan 2', local(2025, 11, 30), local(2026, 0, 3)],
    ['2026-03-04', local(2026, 2, 4), local(2026, 2, 5)],
    ['1772600000 - 1772700000', 1772600000000, 1772700000000],
    ['1772600000000 to 1772700000000', 1772600000000, 1772700000000],
  ];
  for (const [text, from, to] of cases) {
    const w = parse(text);
    assert.deepEqual([w.from, w.to, w.live, w.preset, w.label], [from, to, false, null, `${pn(from)} – ${pn(to)}`], text);
  }
});

test('a range across the March daylight-saving change starts and ends at local midnight', () => {
  const w = parse('2026-03-28 - 2026-03-30');
  assert.deepEqual(span(w), [local(2026, 2, 28), local(2026, 2, 31)]);
  assert.equal(new Date(w.to).getHours(), 0);
  assert.equal(w.to - w.from, 71 * 3600000);
});

test('spaces and case are normalised', () => {
  assert.deepEqual(parse('  PAST   3   Hours '), parse('past 3 hours'));
});

test('text that names no window is null', () => {
  for (const text of ['', 'soon', '3x', 'Foo 4', '2026-03-06 - 2026-03-04', '2026-02-30', '0h']) assert.equal(parse(text), null, text);
});
