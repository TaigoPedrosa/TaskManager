import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { openPage, waitFor } from './browser.mjs';
import { seeded, withLandedRuns } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const bg = (page, sel) => page.eval(`getComputedStyle(${q(sel)}).backgroundColor`);
const WHITE = 'rgb(255, 255, 255)';
const CANVAS = 'rgb(241, 243, 245)';

async function open(path, { variant = 'full', data, ready }) {
  const page = await openPage(data ? { data, path } : { variant, path });
  await waitFor(() => page.eval(`!!${q(ready)}`), `${ready} on ${path}`);
  return page;
}

test('tokens.css holds the canvas colour', () => {
  const css = readFileSync(new URL('../../src/taskmanager/web/static/tokens.css', import.meta.url), 'utf8');
  assert.match(css, /--canvas:\s*#F1F3F5/);
});

for (const [route, ready] of [['now', '#now'], ['decisions', '.ledger'], ['specs', '.page'], ['map', '#map'], ['stats', '.statspage'], ['timeline', '#tleft']]) {
  test(`the ground under #main on /${route} is the canvas colour`, async () => {
    const page = await open(`/#/${route}`, { ready });
    try {
      assert.equal(await bg(page, '#main'), CANVAS);
    } finally {
      await page.close();
    }
  });
}

test('Now draws its column heads and the Ahead pane white, the Ahead pane with a top border', async () => {
  const page = await open('/#/now', { ready: '#ahead' });
  try {
    assert.equal(await bg(page, '.colhead:not(.needs)'), WHITE);
    assert.equal(await bg(page, '#ahead'), WHITE);
    assert.equal(await page.eval(`getComputedStyle(${q('#ahead')}).borderTopWidth`), '1px');
  } finally {
    await page.close();
  }
});

test('a Now column that overflows fades to the canvas its column sits on', async () => {
  const page = await open('/#/now', { data: withLandedRuns(seeded('overflow'), 22), ready: '#ahead' });
  try {
    await waitFor(() => page.eval(`!!${q('.colfade:not(.off)')}`), 'an overflowing column');
    const fade = await page.eval(`(() => { const f = ${q('.colfade:not(.off)')}; return { image: getComputedStyle(f).backgroundImage, col: getComputedStyle(f.parentElement).backgroundColor }; })()`);
    assert.equal(fade.col, 'rgba(0, 0, 0, 0)');
    assert.match(fade.image, /rgb\(241, 243, 245\) 70%/);
  } finally {
    await page.close();
  }
});

test('Stats tiles and charts are white', async () => {
  const page = await open('/#/stats', { ready: '.statspage .tile' });
  try {
    const colours = await page.eval(`[...document.querySelectorAll('.statspage .tile, .statspage .chart')].map((e) => getComputedStyle(e).backgroundColor)`);
    assert.ok(colours.length > 7, `${colours.length} panes`);
    assert.deepEqual([...new Set(colours)], [WHITE]);
  } finally {
    await page.close();
  }
});

test('the Map pane is a white card', async () => {
  const page = await open('/#/map', { ready: '#map' });
  try {
    assert.equal(await bg(page, '#map'), WHITE);
    assert.equal(await page.eval(`getComputedStyle(${q('#map')}).borderRadius`), '12px');
  } finally {
    await page.close();
  }
});

test('each Decisions day card is white, the ledger heading darkens on hover and a hovered day takes the rule colour', async () => {
  const page = await open('/#/decisions', { ready: '.dcard' });
  try {
    const cards = await page.eval(`[...document.querySelectorAll('.dcard')].map((e) => getComputedStyle(e).backgroundColor)`);
    assert.ok(cards.length > 0);
    assert.deepEqual([...new Set(cards)], [WHITE]);
    await page.hover('.ledger>h2');
    assert.equal(await bg(page, '.ledger>h2'), 'rgb(231, 234, 238)');
    await page.hover('.day');
    assert.equal(await bg(page, '.day'), 'rgb(238, 240, 242)');
  } finally {
    await page.close();
  }
});

test('the filter icon button is white on every screen that has one', async () => {
  for (const [route, ready] of [['map', '#map'], ['specs', '.page'], ['decisions', '.dtool'], ['stats', '.statspage'], ['timeline', '#tleft']]) {
    const page = await open(`/#/${route}`, { ready });
    try {
      assert.equal(await bg(page, '.iconbtn.bd[data-act="filter"], .iconbtn.bd[data-dc="filter"], .iconbtn.bd[data-st="filter"]'), WHITE, route);
    } finally {
      await page.close();
    }
  }
});

test('an active filter button keeps the selected background on every view', async () => {
  for (const [route, ready] of [['map', '#map'], ['specs', '.page'], ['decisions', '.dtool'], ['stats', '.statspage'], ['timeline', '#tleft']]) {
    const page = await open(`/#/${route}`, { ready });
    try {
      const sel = '.iconbtn.bd[data-act="filter"], .iconbtn.bd[data-dc="filter"], .iconbtn.bd[data-st="filter"]';
      await page.eval(`${q(sel)}.classList.add('on')`);
      const on = await bg(page, sel);
      await page.eval(`${q(sel)}.classList.remove('on')`);
      assert.notEqual(on, WHITE, route);
      assert.notEqual(on, await bg(page, sel), route);
    } finally {
      await page.close();
    }
  }
});

test('the Timeline left list is a white card', async () => {
  const page = await open('/#/timeline', { ready: '#tleft' });
  try {
    assert.equal(await bg(page, '#tleft'), WHITE);
    assert.equal(await page.eval(`getComputedStyle(${q('#tleft')}).borderRadius`), '12px');
  } finally {
    await page.close();
  }
});
