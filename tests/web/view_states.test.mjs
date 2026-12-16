import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { seeded, withLandedRuns } from './seeded.mjs';

const VARIANTS = ['empty', 'full', 'overflow'];
const READY = {
  now: '.col',
  decisions: '#main',
  specs: '.sprows',
  map: '#map',
  stats: '.statspage',
  timeline: '#tleft',
};

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;
const count = (page, sel) => page.eval(`document.querySelectorAll(${JSON.stringify(sel)}).length`);
const text = (page, sel) => page.eval(`${q(sel)}?.textContent.trim() ?? null`);
const wait = (page, expr, what) => waitFor(() => page.eval(expr), what);
const pad = (n) => String(n).padStart(2, '0');
const localInput = (t) => {
  const d = new Date(t);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
};

async function withView(view, variant, fn, opts = {}) {
  const page = await openPage({ variant, path: `/#/${view}`, ...opts });
  try {
    await waitFor(() => page.eval(`!!${q(READY[view])}`), `the ${view} view`);
    const out = await fn(page);
    assert.deepEqual(page.errors, []);
    return out;
  } finally {
    await page.close();
  }
}

const check = (page, key, on = true) =>
  page.eval(`(() => { const b = ${q(`[data-fk="${key}"]`)}; b.checked = ${on}; b.dispatchEvent(new Event('change', { bubbles: true })); })()`);

async function customWindow(page, button, from, to) {
  await page.click(button);
  await page.eval(`(() => {
    const set = (sel, v) => { const e = ${q('.pop')}.querySelector(sel); e.value = v; e.dispatchEvent(new Event('input', { bubbles: true })); };
    set('[data-from]', ${JSON.stringify(localInput(from))});
    set('[data-to]', ${JSON.stringify(localInput(to))});
  })()`);
  await page.click('.pop [data-apply]');
}

for (const view of Object.keys(READY)) {
  for (const variant of VARIANTS) {
    test(`${view} renders the ${variant} estate with no error and no middle dot`, async () => {
      await withView(view, variant, async (page) => {
        assert.equal(await page.eval('document.body.innerText.includes("\\u00b7")'), false);
      });
    });
  }
}

test('Now counts the cards below the fold and drops the count at the bottom of a column', async () => {
  for (const variant of ['full', 'overflow']) {
    const data = variant === 'overflow' ? withLandedRuns(seeded('overflow'), 22) : undefined;
    await withView('now', variant, async (page) => {
      const m = await page.eval(`(() => {
        const col = ${qa('.col')}.find((c) => c.querySelector('.colbody').scrollHeight > c.querySelector('.colbody').clientHeight);
        if (!col) return null;
        const b = col.querySelector('.colbody');
        const f = col.querySelector('.colfade');
        return { col: col.dataset.col, off: f.classList.contains('off'), n: f.textContent };
      })()`);
      assert.ok(m, `${variant} overflows a column`);
      assert.equal(m.off, false);
      assert.match(m.n, /^\+[1-9]\d*$/);
      const col = `.col[data-col="${m.col}"]`;
      await page.eval(`${q(`${col} .colbody`)}.scrollTop = 1e6`);
      await wait(page, `${q(`${col} .colfade`)}.classList.contains('off')`, 'the count to go');
    }, { data });
  }
});

test('Stats scrolls an overflowing lead list inside itself', async () => {
  await withView('stats', 'overflow', async (page) => {
    const [h, client] = await page.eval(`[${q('.cbody')}.scrollHeight, ${q('.cbody')}.clientHeight]`);
    assert.ok(h > client);
  }, { data: withLandedRuns(seeded('overflow'), 22) });
});

test('a filter nothing matches shows the empty state in each view that filters', async () => {
  await withView('decisions', 'full', async (page) => {
    await page.eval(`DC.filter = { 'sp:ghost': true }; draw()`);
    assert.equal(await count(page, '.dempty'), 1);
    assert.equal(await text(page, '.dempty span'), 'Nothing matches these filters');
  });
  await withView('specs', 'full', async (page) => {
    await page.click('[data-act="filter"]');
    await check(page, 'st:ready');
    await check(page, 'sp:OLD');
    assert.equal(await count(page, '.sprows .trow'), 0);
    assert.equal(await text(page, '.sprows .empty span'), 'Nothing matches these filters');
  });
  await withView('map', 'overflow', async (page) => {
    await page.click('[data-act="filter"]');
    await check(page, 'st:failed');
    assert.equal(await count(page, '.blk'), 0);
    assert.equal(await text(page, '#map .empty span'), 'Nothing matches these filters');
  });
  await withView('stats', 'full', async (page) => {
    await page.click('[data-st="filter"]');
    await page.click('.pop [data-fk="h:antigravity"]');
    assert.equal(await count(page, '.tile'), 0);
    assert.match(await text(page, '.stempty span'), /^No steps from /);
  });
  await withView('timeline', 'full', async (page) => {
    await page.click('[data-act="filter"]');
    await check(page, 'sp:OLD');
    await check(page, 'pl:S1-P1');
    await wait(page, `${qa('#tleft .erow')}.length === 0`, 'a list nothing matches');
    assert.match(await text(page, '#tleft .empty'), /^No events from /);
    assert.match(await text(page, '#tscroll .empty'), /^No steps from /);
  });
});

test('a custom window with no events says so in Timeline and leaves Stats the landing parked now', async () => {
  const now = Date.parse(seeded('full').estate.meta.now);
  const from = now - 3 * 864e5;
  const to = now - 2 * 864e5;
  await withView('stats', 'full', async (page) => {
    await customWindow(page, '[data-st="win"]', from, to);
    await wait(page, `${qa('.tile .tv')}.length > 0 && ${q('.tile .tv')}.textContent === '0'`, 'the empty window');
    assert.equal(await count(page, '.stempty'), 0, 'a landing parked or running now keeps the page');
    assert.equal(await text(page, '.tile:nth-child(5) .tv'), '0s');
    assert.deepEqual(await page.eval(`${qa('.chart')}.find((c) => c.querySelector('h3').firstChild.textContent === 'Slowest merges').querySelectorAll('.hb .ic')`.concat('.length')), 2);
  });
  await withView('timeline', 'full', async (page) => {
    await customWindow(page, '[data-act="win"]', from, to);
    await wait(page, `${qa('#tleft .erow')}.length === 0`, 'an empty list');
    assert.match(await text(page, '#tleft .empty'), /^No events from /);
    assert.match(await text(page, '#tscroll .empty'), /^No steps from /);
  });
});

test('an archived spec renders as done in Specs, Map and Timeline', async () => {
  const { estate } = seeded('full');
  assert.equal(estate.nodes.OLD.archived, true);
  await withView('specs', 'full', async (page) => {
    assert.equal(await page.eval(`${q('.trow[data-id="OLD"] .ic')}.getAttribute('aria-label')`), 'Done');
  });
  await withView('map', 'full', async (page) => {
    assert.ok((await page.eval(`${q('.mapcard[data-id="OLD"]')}.className`)).includes('tint-done'));
  });
  await withView('timeline', 'full', async (page) => {
    const labels = await page.eval(`${qa('.lane [data-act="open"]')}.map((b) => b.dataset.id)`);
    const archived = new Set(estate.runs.filter((r) => estate.nodes[r.node].archived).map((r) => r.node));
    assert.ok(archived.size);
    for (const id of archived) assert.ok(labels.includes(id), id);
  });
});

test('each view of an empty estate shows its own empty state', async () => {
  await withView('now', 'empty', async (page) => {
    assert.equal(await count(page, '.col'), 6);
    assert.equal(await count(page, '.col .card'), 0);
    assert.equal(await count(page, '.colhead .n'), 0);
    assert.equal(await count(page, '.colfade:not(.off)'), 0);
  });
  await withView('decisions', 'empty', async (page) => {
    await wait(page, `!!${q('.dempty')}`, 'the empty ledger');
    assert.equal(await text(page, '.dempty'), 'No decisions');
  });
  await withView('specs', 'empty', async (page) => {
    assert.equal(await count(page, '.sprows .trow'), 0);
    assert.equal(await text(page, '.sprows .empty span'), 'Nothing matches these filters');
  });
  await withView('map', 'empty', async (page) => {
    assert.equal(await count(page, '.blk'), 0);
    assert.equal(await text(page, '#map .empty span'), 'Nothing matches these filters');
  });
  await withView('stats', 'empty', async (page) => {
    assert.equal(await count(page, '.tile'), 0);
    assert.match(await text(page, '.stempty span'), /^No steps from /);
  });
  await withView('timeline', 'empty', async (page) => {
    assert.equal(await count(page, '#tleft .erow'), 1);
    assert.match(await text(page, '#tscroll .empty'), /^No steps from /);
  });
});
