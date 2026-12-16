import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage, key } from './dom.mjs';
import { openPage } from './browser.mjs';
import { seeded } from './seeded.mjs';

function mapPage(variant) {
  const page = loadPage({ url: '/export.html#/map', beforeScripts: (w) => { w.STATIC_DATA = seeded(variant); } });
  page.document.measure = (el) => (el.className === 'mapchips' ? { width: 1000 } : null);
  return page.settle().then(() => page);
}

const tasksOf = (variant, plan) => Object.values(seeded(variant).estate.nodes).filter((n) => n.kind === 'task' && n.parent === plan);
const PLANS = ['S1-P1', 'S1-P2', 'S1-P3', 'S2-P', 'S2-Q'];
const OWN = ['review', 'fix', 'investigate'];
const openTasks = (variant) => PLANS.flatMap((plan) => tasksOf(variant, plan));
const ids = (page, sel) => page.$$(sel).map((e) => e.getAttribute('data-id'));
const taskBlks = (page) => page.$$('.blk').filter((b) => !b.className.includes('stepblk'));
const taskIds = (page) => taskBlks(page).map((b) => b.getAttribute('data-id'));
const px = (el, prop) => parseFloat(new RegExp(`${prop}:([-\\d.]+)px`).exec(el.getAttribute('style'))[1]);
const route = (page) => JSON.parse(page.run('JSON.stringify(route)'));

function check(page, k, on = true) {
  const box = page.$(`[data-fk="${k}"]`);
  box.checked = on;
  box.dispatchEvent(new page.window.Event('change'));
}

test('at tasks depth each task is a block with one step icon per scheduled wave', async () => {
  const page = await mapPage('full');
  const tasks = openTasks('full');
  assert.deepEqual(taskIds(page).sort(), tasks.map((t) => t.id).sort());
  for (const t of tasks) {
    const blk = page.$(`.blk[data-id="${t.id}"]`);
    assert.equal(blk.querySelectorAll('.mapcell').length, t.sched.length, t.id);
    assert.equal(blk.querySelectorAll('.mapcell .mono').length, 1, t.id);
    assert.equal(blk.querySelector('.mapcell .mono').textContent, t.id.slice(t.parent.length + 1));
    const tops = blk.querySelectorAll('.mapcell').map((c) => px(c, 'top'));
    assert.deepEqual(tops, t.sched.map(([w]) => (w - t.sched[0][0]) * 24), t.id);
  }
  // The seeded steps ran one after another, so the current wave is past what the map's layout-free
  // DOM can scroll to until the canvas has a height.
  const map = page.$('#map');
  map.scrollHeight = 5000;
  map.clientHeight = 500;
  page.run("MAP.scroll = null; mapPaint(document.getElementById('main'))");
  assert.equal(page.$('#map').scrollTop, (seeded('full').estate.meta.wave - 5) * 24);
});

test('at plans depth each plan is one block with the step icons of its waves', async () => {
  const page = await mapPage('full');
  page.$('[data-act="depth"][data-k="plans"]').click();
  assert.deepEqual(ids(page, '.blk'), ['S1-P1', 'S1-P2', 'S1-P3', 'S1', 'S2-P', 'S2-Q', 'S2']);
  assert.equal(page.$('[data-act="depth"][data-k="plans"]').getAttribute('aria-checked'), 'true');
  assert.equal(page.$('[data-act="depth"][data-k="tasks"]').getAttribute('aria-checked'), 'false');
  const { nodes } = seeded('full').estate;
  const own = (id) => nodes[id].sched.filter(([w, k]) => w != null && OWN.includes(k)).map(([w]) => w);
  const waves = [...PLANS.map((plan) => new Set([...tasksOf('full', plan).flatMap((t) => t.sched.map(([w]) => w)), ...own(plan)])), new Set(own('S1')), new Set(own('S2'))];
  assert.equal(page.$$('.mapwave').length, waves.reduce((n, w) => n + w.size, 0));
  assert.equal(page.$$('.mapmerge').length, PLANS.length + 2);
  assert.equal(page.$('.mapmerge .mono').textContent, String(seeded('full').estate.nodes['S1-P1'].merge));
  page.$('[data-act="depth"][data-k="tasks"]').click();
  assert.equal(taskBlks(page).length, openTasks('full').length);
});

test('the wave gutter numbers every wave and marks the current one', async () => {
  const { meta } = seeded('full').estate;
  const page = await mapPage('full');
  const rows = page.$$('.mapwn').map((e) => e.textContent);
  assert.equal(rows.length, meta.total);
  assert.equal(rows[meta.wave - 1], `now ${meta.wave}`);
  assert.equal(rows[0], '1');
});

test('an empty estate shows the empty state', async () => {
  const page = await mapPage('empty');
  assert.equal(taskBlks(page).length, 0);
  assert.equal(page.$('#map .empty span').textContent, 'Nothing matches these filters');
  assert.equal(page.$('#map .empty button').textContent, 'Clear filters');
});

test('an overflowing plan lays its tasks in lanes and keeps every one', async () => {
  const page = await mapPage('overflow');
  const tasks = tasksOf('overflow', 'S1-P1');
  assert.equal(taskBlks(page).length, tasks.length);
  const lefts = new Set(taskBlks(page).map((b) => px(b, 'left')));
  const spans = tasks.map((t) => [t.sched[0][0], t.sched.at(-1)[0]]);
  const deepest = Math.max(...spans.flatMap(([a]) => [spans.filter(([s, e]) => s <= a && a <= e).length]));
  assert.ok(deepest > 5);
  assert.equal(lefts.size, deepest);
  const spec = seeded('overflow').estate.nodes.S1;
  const ownColumn = spec.sched.some(([w, k]) => w != null && OWN.includes(k)) ? 150 + 24 : 0;
  assert.equal(px(page.$('.mapcanvas'), 'width'), 80 + (deepest * 112 - 8) + 24 + ownColumn + 8 + 16);
});

test('a filter no node matches shows the empty state and Clear filters brings the map back', async () => {
  const page = await mapPage('overflow');
  page.$('[data-act="filter"]').click();
  check(page, 'st:failed');
  assert.equal(taskBlks(page).length, 0);
  assert.equal(page.$('#map .empty span').textContent, 'Nothing matches these filters');
  assert.equal(page.$$('.chip.filt').length, 1);
  page.$('#map .empty button').click();
  assert.equal(taskBlks(page).length, tasksOf('overflow', 'S1-P1').length);
  assert.equal(page.$$('.chip.filt').length, 0);
});

test('the filter card filters by state, by plan and by spec, and each filter clears from its chip', async () => {
  const page = await mapPage('full');
  const all = openTasks('full').length;
  const first = tasksOf('full', 'S1-P1').length;
  page.$('[data-act="filter"]').click();
  const groups = page.$$('.pop h4').map((h) => h.textContent);
  assert.deepEqual(groups, ['Spec', 'Plan', 'State']);
  assert.equal(page.$('[data-fk="st:done"]').closest('label').textContent.trim(), 'Done');

  check(page, 'st:ready');
  const ready = taskIds(page);
  assert.ok(ready.length > 0 && ready.length < all);
  assert.ok(ready.every((id) => page.$(`.blk[data-id="${id}"]`).className.includes('tint-ready')));
  assert.equal(page.$('[data-act="filter"]').classList.contains('on'), true);
  const chip = page.$('.chip.filt');
  assert.equal(chip.textContent.trim(), 'StateReady');
  chip.querySelector('[data-act="unset"]').click();
  assert.equal(taskBlks(page).length, all);
  assert.equal(page.$('[data-act="filter"]').classList.contains('on'), false);
  assert.equal(page.$('.pop'), null, 'a click outside the card closes it');
  page.$('[data-act="filter"]').click();
  assert.equal(page.$$('.pop input').filter((i) => i.checked).length, 0, 'the card shows the filters that are on');

  check(page, 'pl:S1-P1');
  assert.equal(taskBlks(page).length, first);
  assert.equal(page.$$('.mapcard').length, 0, 'no plan of OLD is selected');
  check(page, 'pl:OLD-P');
  assert.equal(taskBlks(page).length, first);
  assert.equal(page.$$('.mapcard').length, 1);
  check(page, 'pl:S1-P1', false);
  assert.equal(taskBlks(page).length, 0);
  assert.equal(page.$$('.mapcard').length, 1);
  check(page, 'sp:S1');
  assert.equal(page.$$('.mapcard').length, 0, 'OLD is outside the spec filter');
  assert.equal(page.$$('.blk').length, 0, 'S1-P1 is outside the plan filter');
  assert.equal(page.$$('.chip.filt').length, 2);
  page.$('.pop [data-clear]').click();
  assert.equal(page.$$('.chip.filt').length, 0);
  assert.equal(taskBlks(page).length, all);
});

test('a plan filter keeps only that plan and the state filter hides collapsed specs that are not landed', async () => {
  const page = await mapPage('full');
  page.$('[data-act="filter"]').click();
  check(page, 'st:blocked');
  assert.equal(page.$$('.mapcard').length, 0);
  check(page, 'st:done');
  assert.deepEqual(ids(page, '.mapcard'), ['FIN']);
  assert.ok(ids(page, '.blk').includes('S1-P1-landed'));
});

test('a finished spec folds into a card drawn with its own state icon and tint', async () => {
  const page = await mapPage('full');
  const cardOf = (id) => page.$(`.mapcard[data-id="${id}"]`);
  assert.ok(cardOf('FIN').className.includes('tint-done'));
  assert.equal(cardOf('FIN').querySelector('.ic').getAttribute('aria-label'), 'Done');
  assert.ok(cardOf('OLD').className.includes('tint-abandoned'));
  assert.equal(cardOf('OLD').querySelector('.ic').getAttribute('aria-label'), 'Abandoned');
  assert.equal(page.$$('.mapcard').length, 2);
  const card = () => page.$('.mapcard[data-id="OLD"]');
  assert.equal(card().getAttribute('aria-expanded'), 'false');
  assert.equal(page.$$('.mapspec[data-id="OLD"]').length, 0);
  card().click();
  assert.equal(page.$$('.mapcard').length, 1);
  const head = page.$('.mapspec[data-id="OLD"]');
  assert.equal(head.getAttribute('aria-expanded'), 'true');
  assert.equal(page.document.activeElement, head, 'focus stays on the control that was toggled');
  assert.ok(page.$('.mapplan[data-id="OLD-P"]'), 'its plan column shows');
  const down = key(head, 'Enter');
  assert.equal(down.defaultPrevented, true);
  assert.equal(card().getAttribute('data-id'), 'OLD');
  key(card(), 'Enter');
  assert.equal(page.$$('.mapcard').length, 1);
  assert.ok(page.$('.mapspec[data-id="OLD"]'));
});

test('a block, a plan header and an open spec label open their item, by click and by Enter', async () => {
  const page = await mapPage('full');
  page.$('.blk[data-id="S1-P1-ready"]').click();
  assert.equal(route(page).item, 'S1-P1-ready');
  assert.ok(page.$('.blk[data-id="S1-P1-ready"]').className.includes('sel'));
  key(page.$('.mapplan[data-id="S1-P1"]'), 'Enter');
  assert.equal(route(page).item, 'S1-P1');
  page.$('.mapspec[data-id="S1"]').click();
  assert.equal(route(page).item, 'S1');
});

test('a redraw keeps the filter, the depth and the scroll position', async () => {
  const page = await mapPage('full');
  page.$('[data-act="depth"][data-k="plans"]').click();
  page.$('[data-act="filter"]').click();
  check(page, 'st:ready');
  page.$('#map').scrollLeft = 0;
  page.$('#map').scrollHeight = 5000;
  page.$('#map').clientHeight = 500;
  page.$('#map').scrollTop = 123;
  page.run('draw()');
  assert.equal(page.$('.chip.filt').textContent.trim(), 'StateReady');
  assert.equal(page.$('[data-act="depth"][data-k="plans"]').getAttribute('aria-checked'), 'true');
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(MAP.scroll)')), [0, 123]);
});

test('the depth switch sits with the filter button and the header follows the scroll', async () => {
  for (const width of [1440, 768, 375]) {
    const page = await openPage({ variant: 'overflow', path: '/#/map', width, height: 400 });
    try {
      const at = (sel) => `JSON.parse(JSON.stringify(document.querySelector(${JSON.stringify(sel)}).getBoundingClientRect()))`;
      const seg = await page.eval(at('.seg'));
      const filter = await page.eval(at('[data-act="filter"]'));
      assert.ok(Math.abs(seg.top + seg.height / 2 - (filter.top + filter.height / 2)) < 1, `${width}: same row`);
      assert.ok(filter.left >= seg.right, `${width}: filter follows the depth switch`);

      const pinned = await page.eval(`(() => {
        const m = document.querySelector('#map');
        m.scrollTo(37, 61);
        const read = () => {
          const h = document.querySelector('#mhead').getBoundingClientRect();
          const g = document.querySelector('#mgut').getBoundingClientRect();
          const b = m.getBoundingClientRect();
          return { top: h.top - b.top - m.clientTop, left: g.left - b.left - m.clientLeft, st: m.scrollTop, sl: m.scrollLeft, maxLeft: m.scrollWidth - m.clientWidth };
        };
        const settled = (v) => v.st === 61 && v.top === 0 && v.left === 0;
        const deadline = performance.now() + 10000;
        return new Promise((r) => {
          const poll = () => {
            const v = read();
            if (settled(v) || performance.now() > deadline) r(v);
            else requestAnimationFrame(poll);
          };
          requestAnimationFrame(poll);
        });
      })()`);
      assert.equal(pinned.st, 61);
      assert.equal(pinned.sl, Math.min(37, pinned.maxLeft));
      if (width < 1440) assert.equal(pinned.sl, 37, `${width}: the map scrolls sideways`);
      assert.equal(pinned.top, 0);
      assert.equal(pinned.left, 0);
      assert.deepEqual(page.errors, []);
    } finally {
      await page.close();
    }
  }
});

test('chips that do not fit give way to +N, and a chip in its card removes its filter', async () => {
  const page = await openPage({ variant: 'full', path: '/#/map', width: 375 });
  try {
    await page.eval(`(() => { for (const k of ['st:ready', 'st:blocked', 'st:failed', 'st:held', 'sp:S1', 'pl:S1-P1']) MAP.f[k] = true; draw(); })()`);
    const shown = await page.eval(`document.querySelectorAll('.mapchips > .chip.filt').length`);
    const total = await page.eval(`Object.keys(MAP.f).length`);
    assert.ok(shown < total, 'some chips are cut');
    assert.equal(await page.eval(`document.querySelector('.mapchips > .chip.more').textContent`), `+${total - shown}`);
    await page.click('.mapchips > .chip.more');
    await page.click('.pop .chiplist [data-act="unset"]');
    assert.equal(await page.eval(`Object.keys(MAP.f).length`), total - 1);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('the map holds no text but node data and the prototype labels', async () => {
  const page = await mapPage('full');
  const { nodes, meta } = seeded('full').estate;
  const known = new Set(['Plans', 'Tasks', 'REVIEW', 'FIX', 'INVESTIGATE', `now ${meta.wave}`]);
  Object.values(nodes).forEach((n) => known.add(n.id).add(n.parent ? n.id.slice(n.parent.length + 1) : n.id));
  const words = page.$$('#map .mono, .toolbar button').map((e) => e.textContent.trim()).filter(Boolean);
  assert.ok(words.length > 20);
  for (const w of words) assert.ok(known.has(w) || /^\d+(\/\d+)?$/.test(w), w);
});

test('only Enter acts on a key press', async () => {
  const page = await mapPage('full');
  const down = key(page.$('.mapcard'), 'a');
  assert.equal(down.defaultPrevented, false);
  assert.equal(page.$$('.mapcard').length, 2);
});

test('rows alternate their fill and the current wave is selected', async () => {
  const page = await mapPage('full');
  const { wave } = seeded('full').estate.meta;
  page.$$('.maprow').forEach((row, i) => {
    const w = i + 1;
    const fill = w === wave ? 'var(--sel)' : w % 2 ? '#fff' : 'var(--alt)';
    assert.ok(row.getAttribute('style').includes(`background:${fill}`), `wave ${w}`);
  });
});

test('a plan without a landing wave is one row tall and draws no landing line', async () => {
  const page = await mapPage('full');
  page.run(`${JSON.stringify(PLANS)}.forEach((id) => { delete store.estate.nodes[id].merge; }); Object.values(store.estate.nodes).forEach((n) => { n.sched = n.sched.filter((x) => x[1] !== 'merge' || n.kind === 'task'); delete n.merge; }); MAP.depth = 'plans'; draw()`);
  assert.equal(page.$$('.mapmerge').length, 0);
  assert.equal(px(page.$('.blk[data-id="S1-P1"]'), 'height'), 20);
});

test('a removal click in a chip list answers only on the map', async () => {
  const page = await mapPage('full');
  page.run(`MAP.f['st:ready'] = true; route.view = 'specs'`);
  const host = page.document.createElement('div');
  host.className = 'chiplist';
  host.innerHTML = '<button data-act="unset" data-k="st:ready"></button>';
  page.document.body.appendChild(host);
  host.querySelector('button').click();
  assert.equal(page.run(`MAP.f['st:ready']`), true);
});

test('an expanded spec draws every exited task its collapsed card counted under the state filter', async () => {
  const page = await mapPage('full');
  page.$('[data-act="filter"]').click();
  check(page, 'st:deferred');
  page.$('.mapcard[data-id="FIN"]').click();
  assert.deepEqual(ids(page, '.blk'), ['FIN-P-d']);
  page.$('[data-act="filter"]').click();
  check(page, 'st:deferred', false);
  check(page, 'st:superseded');
  assert.deepEqual(ids(page, '.blk'), ['FIN-P-s']);
});

test('a state filter on Deferred keeps the folded spec holding a deferred task, and a plan column shows on its own state', async () => {
  const page = await mapPage('full');
  page.$('[data-act="filter"]').click();
  check(page, 'st:deferred');
  assert.deepEqual(ids(page, '.mapcard'), ['FIN']);
  check(page, 'st:deferred', false);
  check(page, 'st:running');
  assert.ok(ids(page, '.mapplan').includes('S1-P3'));
  assert.deepEqual(ids(page, '.blk').filter((id) => id.startsWith('S1-P3')), []);
});
