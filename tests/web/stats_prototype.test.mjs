import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { openPage, waitFor } from './browser.mjs';

const html = readFileSync(fileURLToPath(new URL('../../design/stats.dc.html', import.meta.url)), 'utf8');
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;

async function open() {
  const page = await openPage({ html, path: '/' });
  await waitFor(() => page.eval('!!document.querySelector("[data-stats]")'), 'the stats page');
  return page;
}

const pick = (page, preset) => page.eval(`(() => { document.querySelector('[data-st="win"]').click(); document.querySelector('[data-preset="${preset}"]').click(); })()`);
const filter = (page, key) => page.eval(`(() => { document.querySelector('[data-st="filter"]').click(); const c = document.querySelector('[data-fk="${key}"]'); c.checked = true; c.dispatchEvent(new Event('change', { bubbles: true })); document.querySelector('[data-done]').click(); })()`);
const rows = (page, title) => page.eval(`(() => { const c = ${qa('.chart')}.find((x) => x.querySelector('h3').firstChild.textContent === ${JSON.stringify(title)}); return [...c.querySelectorAll('.hb .mono, tr td:nth-child(2)')].map((e) => e.textContent.trim()); })()`);

test('the window picker and the spec and harness filters change slowest checks and longest waits', async () => {
  const page = await open();
  try {
    const week = { checks: await rows(page, 'Slowest checks'), waits: await rows(page, 'Longest waits') };
    assert.equal(week.checks.length, 5, 'a week holds the checks run inside it');
    assert.equal(week.waits.length, 4, 'a week holds the waits that overlap it');
    await pick(page, '1h');
    const hour = { checks: await rows(page, 'Slowest checks'), waits: await rows(page, 'Longest waits') };
    assert.deepEqual(hour.checks, [], 'a past hour holds no check');
    assert.deepEqual(hour.waits.sort(), ['decision-s2-r-config-failed', 'decision-web-rework-wall-time-set'], 'a past hour holds only the waits still open');
    await pick(page, '7d');
    await filter(page, 'sp:S3');
    assert.deepEqual(await rows(page, 'Slowest checks'), ['S3-PROBE']);
    assert.deepEqual(await rows(page, 'Longest waits'), ['decision-s3-export-abandon']);
  } finally {
    await page.close();
  }
});

test('the harness filter applies to every merge figure', async () => {
  const page = await open();
  try {
    await filter(page, 'h:codex');
    const nodes = await rows(page, 'Slowest merges');
    assert.ok(nodes.length > 0, 'codex merged something');
    const codex = new Set(['S2-Q-HARNESS', 'S2-R-STEPS', 'S3-PROBE']);
    for (const n of nodes) assert.ok(codex.has(n), `${n} is not a codex node`);
    const tiles = await page.eval(`${qa('.tile')}.map((t) => t.textContent.trim())`);
    const merges = tiles.find((t) => t.startsWith('Merges'));
    const [, ok, ended] = /(\d+) of (\d+)/.exec(merges);
    assert.ok(Number(ended) <= 4, `Merges counts ${ended} landings, only the codex ones are expected`);
    assert.ok(Number(ok) <= Number(ended));
    const bars = await page.eval(`${qa('#main .c')}.length`);
    assert.ok(bars > 0);
  } finally {
    await page.close();
  }
});

test('the first-pass review dots fill in proportion to clean over reviewed', async () => {
  const page = await open();
  try {
    await pick(page, '30d');
    const tile = await page.eval(`(() => { const t = ${qa('.tile')}.find((x) => x.textContent.trim().startsWith('First-pass review')); const dots = [...t.querySelectorAll('.tg i')]; return { text: t.querySelector('.tv').textContent, dots: dots.length, filled: dots.filter((d) => d.style.background).length }; })()`);
    const [, clean, reviewed] = /(\d+) of (\d+)/.exec(tile.text);
    assert.equal(tile.dots, Math.min(Number(reviewed), 12));
    assert.equal(tile.filled, Number(reviewed) > 12 ? Math.round((Number(clean) / Number(reviewed)) * 12) : Number(clean));
    assert.ok(Number(reviewed) > 12, 'the fixture reviews more tasks than it draws dots for');
  } finally {
    await page.close();
  }
});

test('a running and a needs-agent merge are reachable in the page', async () => {
  const page = await open();
  try {
    await pick(page, '30d');
    const labels = await page.eval(`${qa('.chart .hb .ic[aria-label]')}.map((e) => e.getAttribute('aria-label'))`);
    assert.ok(labels.includes('running'), 'Slowest merges lists the running merge');
    const tips = await page.eval(`${qa('.tile i[data-tip]')}.map((e) => e.getAttribute('data-tip'))`);
    assert.ok(tips.some((t) => t.endsWith('parked')), 'Merges draws the needs-agent merge');
  } finally {
    await page.close();
  }
});

test('every clickable row and the settings cog act, and every tooltip row takes keyboard focus', async () => {
  const page = await open();
  try {
    const dead = await page.eval(`${qa('tr.click')}.filter((r) => !r.hasAttribute('data-st')).length`);
    assert.equal(dead, 0, 'a clickable row without a handler');
    const unfocusable = await page.eval(`${qa('#main .hb[data-tip], #main .c[data-tip]')}.filter((e) => !e.hasAttribute('tabindex')).length`);
    assert.equal(unfocusable, 0, 'a tooltip row the keyboard cannot reach');
    await page.eval(`document.querySelector('tr.click[data-k="S3"]').click()`);
    assert.deepEqual(await page.eval(`${qa('.chip.filt')}.map((e) => e.textContent.trim())`), ['SpecS3']);
    await page.eval(`document.querySelector('.cog').click()`);
    assert.equal(await page.eval(`document.querySelector('.pop[aria-label="Settings"]') !== null`), true);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});
