import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadPage } from './dom.mjs';
import { openPage } from './browser.mjs';
import { seeded } from './seeded.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const ICONS = JSON.parse(fs.readFileSync(path.join(here, '../../src/taskmanager/web/static/icons.json'), 'utf8'));

const decision = (n) => ({ ...seeded('full').estate.decisions.find((d) => d.state === 'open'), id: `decision-open-${n}`, raised: `2026-01-01T00:00:${String(n % 60).padStart(2, '0')}+00:00` });

function live(open) {
  const page = loadPage({ url: '/now' });
  page.socket.open();
  const estate = seeded('empty').estate;
  page.socket.message({ type: 'snapshot', re: 1, hash: 'h0', estate: { ...estate, decisions: Array.from({ length: open }, (_, i) => decision(i)) }, windows: {}, bodies: {} });
  let n = 0;
  const update = (count) => page.socket.message({ type: 'update', re: null, hash: `h${++n}`, items: Array.from({ length: count }, (_, i) => ({ op: 'decision', decision: decision(i) })) });
  return { page, update };
}

// The digit is the second path; the first is the shared ring.
const glyph = (name) => ICONS[name].match(/<path d="([^"]+)"/g)[1].match(/d="([^"]+)"/)[1];
const button = (page) => page.$('#nav button[data-view="decisions"]');
const drawn = (page) => {
  const b = button(page);
  return { icon: b.querySelector('svg.i')?.innerHTML ?? null, name: b.getAttribute('aria-label'), tip: b.getAttribute('data-tip'), color: b.querySelector('.ic.st-waiting') !== null };
};

test('one to nine open decisions draw the numbered circle in the needs colour and name the count', () => {
  for (const n of [1, 5, 9]) {
    const { page } = live(n);
    const d = drawn(page);
    assert.ok(d.icon.includes(glyph(`circle-number-${n}`)), `${n}: its own digit`);
    assert.equal(d.name, `Decisions, ${n} open`);
    assert.equal(d.tip, null);
    assert.ok(d.color, `${n}: coloured by the needs token`);
    assert.equal(page.$('.cnt'), null);
  }
});

test('ten or more open decisions draw the dots circle with the count as its tip', () => {
  const { page } = live(12);
  const d = drawn(page);
  assert.ok(d.icon.includes('M8 12l0 .01'));
  assert.equal(d.name, 'Decisions, 12 open');
  assert.equal(d.tip, '12 open');
});

test('with none open the Decisions button draws the help icon and is named by its label alone', () => {
  const { page } = live(0);
  const d = drawn(page);
  assert.ok(d.icon.includes('M9 9.5a3 2.5 0 016 0'));
  assert.equal(d.name, null);
  assert.equal(button(page).textContent.trim(), 'Decisions');
});

test('a live frame that changes the open count redraws the icon and the name', () => {
  const { page, update } = live(2);
  assert.equal(drawn(page).name, 'Decisions, 2 open');
  update(3);
  assert.equal(drawn(page).name, 'Decisions, 3 open');
  assert.ok(drawn(page).icon.includes(glyph('circle-number-3')));
  update(10);
  assert.equal(drawn(page).tip, '10 open');
});

test('icons.json holds the numbered circles and the dots circle as stroke bodies', () => {
  for (const name of [...Array.from({ length: 9 }, (_, i) => `circle-number-${i + 1}`), 'dots-circle-horizontal']) {
    assert.match(ICONS[name], /^<(path|circle)\b/, name);
    assert.ok(!/fill=|stroke=|<svg/.test(ICONS[name]), `${name}: styled by the icon wrapper`);
  }
});

test('a 60-character estate name keeps the same width at 1440 and 1100 px', async () => {
  const data = seeded('full');
  data.estate.meta.estate = 'e'.repeat(60);
  const page = await openPage({ data });
  try {
    const width = () => page.eval(`document.getElementById('estate').getBoundingClientRect().width`);
    const wide = await width();
    await page.resize(1100, 900);
    assert.equal(await width(), wide);
    assert.equal(await page.eval(`getComputedStyle(document.getElementById('estate')).flexShrink`), '0', 'a narrower bar takes its room from the nav, never the name');
  } finally {
    await page.close();
  }
});
