import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage, key } from './dom.mjs';
import { openPage } from './browser.mjs';
import { seeded } from './seeded.mjs';

async function specsPage(variant, mutate) {
  const data = structuredClone(seeded(variant));
  if (mutate) mutate(data.estate);
  const page = loadPage({ url: '/export.html#/specs', beforeScripts: (w) => { w.STATIC_DATA = data; } });
  page.document.measure = (el) => (el.className === 'spchips' ? { width: 1000 } : null);
  await page.settle();
  return page;
}

const ids = (page) => page.$$('.trow').map((r) => r.getAttribute('data-id'));
const row = (page, id) => page.$(`.trow[data-id="${id}"]`);
const route = (page) => JSON.parse(page.run('JSON.stringify(route)'));
const expandAll = (page) => {
  while (label(page) !== 'Collapse all' || !page.$('.trow[data-id="S1-P1-ready"]')) page.$('[data-act="treeall"]').click();
};
const label = (page) => page.$('[data-act="treeall"]').getAttribute('aria-label');
const lead = (r) => r.children.filter((c) => c.className.split(' ').includes('ic'));
const nodes = (variant) => seeded(variant).estate.nodes;

test('one row per node, a spec open and a plan shut, with no header row', async () => {
  const page = await specsPage('full');
  assert.deepEqual(ids(page), ['S1', 'S1-P1', 'S1-P2', 'S1-P3', 'S2', 'S2-P', 'S2-Q', 'OLD', 'FIN']);
  assert.equal(page.$$('.sprows .spcard').length, 4);
  row(page, 'S1-P1').querySelector('[data-act="tog"]').click();
  assert.deepEqual(ids(page), ['S1', 'S1-P1', ...Object.values(nodes('full')).filter((n) => n.parent === 'S1-P1').map((n) => n.id), 'S1-P2', 'S1-P3', 'S2', 'S2-P', 'S2-Q', 'OLD', 'FIN']);
});

test('a task row has a state chip and no leading icon, a plan row has the icon and the progress', async () => {
  const page = await specsPage('full');
  expandAll(page);
  const task = row(page, 'S1-P1-ready');
  assert.equal(lead(task).length, 0);
  assert.equal(task.querySelector('.prog .chip.stchip .trunc').textContent, 'Ready');
  assert.equal(task.querySelectorAll('.segs').length, 0);
  assert.equal(row(page, 'S1-P1-blocked').querySelector('.chip .trunc').textContent, 'Blocked');
  const plan = row(page, 'S1-P1');
  assert.equal(lead(plan).length, 1);
  assert.equal(plan.querySelectorAll('.prog .segs i').length, 16);
  assert.match(plan.querySelector('.prog .mono').textContent, /^\d+\/\d+$/);
  assert.equal(plan.querySelector('.nm .mono').textContent, 'P1');
  assert.equal(plan.querySelector('.nm .sec').textContent, nodes('full')['S1-P1'].title);
  assert.equal(row(page, 'S1').querySelector('.nm .mono').textContent, 'S1');
});

test('attention counts follow the model and a verification that failed before any run adds nothing', async () => {
  const count = (page, id) => row(page, id).querySelectorAll('.att > span').map((s) => s.textContent.trim());
  const page = await specsPage('full');
    for (const id of ['S1', 'S1-P1', 'OLD']) {
    const a = page.run(`attention(store.estate.nodes[${JSON.stringify(id)}])`);
    assert.equal(count(page, id).length, Object.values(a).filter(Boolean).length, id);
  }
  const before = count(page, 'S1-P1');
  const bumped = await specsPage('full', (e) => { e.nodes['S1-P1-ready'].verify_failing = 1; });
  assert.deepEqual(count(bumped, 'S1-P1'), before);
  assert.equal(bumped.run("runsOf('S1-P1-ready').length"), 0);
});

test('the chevron toggles without opening the item and a row opens its item by click and by Enter', async () => {
  const page = await specsPage('full');
  row(page, 'S1-P1').querySelector('[data-act="tog"]').click();
  assert.equal(route(page).item, undefined);
  assert.ok(ids(page).includes('S1-P1-ready'));
  const down = key(row(page, 'S1-P1').querySelector('[data-act="tog"]'), 'Enter');
  assert.equal(down.defaultPrevented, true);
  assert.ok(!ids(page).includes('S1-P1-ready'));
  assert.equal(route(page).item, undefined);
  row(page, 'S1-P1').click();
  assert.equal(route(page).item, 'S1-P1');
  assert.ok(row(page, 'S1-P1').className.includes('sel'));
  key(row(page, 'S1'), 'Enter');
  assert.equal(route(page).item, 'S1');
  assert.equal(key(row(page, 'S1'), 'a').defaultPrevented, false);
  assert.equal(key(row(page, 'S1'), ' ').defaultPrevented, false);
});

test('Collapse all closes every spec and plan and Expand all opens them, by click and by key', async () => {
  const page = await specsPage('full');
  const btn = () => page.$('[data-act="treeall"]');
  assert.equal(label(page), 'Collapse all');
  assert.equal(btn().getAttribute('data-tip'), 'Collapse all');
  assert.equal(btn().tabIndex, 0);
  btn().click();
  assert.deepEqual(ids(page), ['S1', 'S2', 'OLD', 'FIN']);
  assert.equal(label(page), 'Expand all');
  assert.equal(btn().getAttribute('data-tip'), 'Expand all');
  btn().click();
  const all = Object.values(nodes('full')).filter((n) => n.parent !== 'OLD-P' && n.id !== 'OLD-P');
  assert.equal(ids(page).length, Object.keys(nodes('full')).length);
  assert.ok(all.length < ids(page).length);
  assert.equal(label(page), 'Collapse all');
  for (const k of ['Enter', ' ']) {
    assert.equal(key(btn(), k).defaultPrevented, true);
    assert.equal(label(page), 'Expand all', k);
    assert.deepEqual(ids(page), ['S1', 'S2', 'OLD', 'FIN']);
    key(btn(), k);
    assert.equal(label(page), 'Collapse all', k);
  }
});

test('the toggle keeps focus after the list redraws', async () => {
  const page = await specsPage('full');
  page.$('[data-act="treeall"]').focus();
  page.$('[data-act="treeall"]').click();
  assert.equal(page.document.activeElement, page.$('[data-act="treeall"]'));
  const tog = row(page, 'S1').querySelector('[data-act="tog"]');
  tog.focus();
  tog.click();
  assert.equal(page.document.activeElement, row(page, 'S1').querySelector('[data-act="tog"]'));
});

test('a finished spec reads its own end state, shut and listed last, and its exited tasks read Deferred and Superseded', async () => {
  const page = await specsPage('full');
  const specs = ids(page).filter((id) => !id.includes('-'));
  assert.deepEqual(specs.slice(-2).sort(), ['FIN', 'OLD']);
  const old = row(page, 'OLD');
  assert.equal(lead(old)[0].getAttribute('aria-label'), 'Abandoned');
  assert.equal(lead(row(page, 'FIN'))[0].getAttribute('aria-label'), 'Done');
  for (const id of ['OLD', 'FIN']) assert.equal(row(page, id).querySelector('[data-act="tog"]').getAttribute('aria-expanded'), 'false', id);
  assert.equal(old.querySelector('.prog .mono'), null);
  old.querySelector('[data-act="tog"]').click();
  assert.equal(lead(row(page, 'OLD-P'))[0].getAttribute('aria-label'), 'Abandoned');
  row(page, 'FIN').querySelector('[data-act="tog"]').click();
  row(page, 'FIN-P').querySelector('[data-act="tog"]').click();
  assert.equal(row(page, 'FIN-P-d').querySelector('.chip').textContent.trim(), 'Deferred');
  assert.equal(row(page, 'FIN-P-s').querySelector('.chip').textContent.trim(), 'Superseded');
});

test('an empty estate shows the empty state', async () => {
  const page = await specsPage('empty');
  assert.deepEqual(ids(page), []);
  assert.equal(page.$('.sprows .empty span').textContent, 'Nothing matches these filters');
  assert.equal(page.$('.sprows .empty button').textContent, 'Clear filters');
});

test('the state and spec filters narrow the tree, show every match open, and clear from their chips', async () => {
  const page = await specsPage('full');
  const check = (k, on = true) => {
    const box = page.$(`[data-fk="${k}"]`);
    box.checked = on;
    box.dispatchEvent(new page.window.Event('change'));
  };
  page.$('[data-act="filter"]').click();
  assert.deepEqual(page.$$('.pop h4').map((h) => h.textContent), ['State', 'Spec']);
  check('st:ready');
  assert.ok(ids(page).includes('S1-P1-ready'));
  assert.ok(!ids(page).includes('S1-P1-blocked'));
  assert.ok(!ids(page).includes('OLD'));
  assert.equal(page.$('[data-act="filter"]').classList.contains('on'), true);
  assert.equal(page.$('.chip.filt').textContent.trim(), 'StateReady');
  assert.equal(page.document.querySelector('.pop') !== null, true, 'the card stays open');
  check('sp:OLD');
  assert.deepEqual(ids(page), []);
  assert.equal(page.$('.sprows .empty span').textContent, 'Nothing matches these filters');
  page.$('.sprows .empty button').click();
  assert.equal(page.$$('.chip.filt').length, 0);
  assert.deepEqual(ids(page), ['S1', 'S1-P1', 'S1-P2', 'S1-P3', 'S2', 'S2-P', 'S2-Q', 'OLD', 'FIN']);
  page.$('[data-act="filter"]').click();
  check('st:done');
  page.$('.chip.filt [data-act="unset"]').click();
  assert.equal(page.$$('.chip.filt').length, 0);
});

test('a state filter on Deferred shows the spec and plan holding a deferred task and that task alone', async () => {
  const page = await specsPage('full');
  page.$('[data-act="filter"]').click();
  const box = page.$('[data-fk="st:deferred"]');
  box.checked = true;
  box.dispatchEvent(new page.window.Event('change'));
  assert.deepEqual(ids(page), ['FIN', 'FIN-P', 'FIN-P-d']);
  page.$('.chip.filt [data-act="unset"]').click();
  assert.deepEqual(ids(page), ['S1', 'S1-P1', 'S1-P2', 'S1-P3', 'S2', 'S2-P', 'S2-Q', 'OLD', 'FIN']);
  assert.equal(page.$('[data-act="filter"]').classList.contains('on'), false);
});

test('the state filter reaches a plan whose own state matches under a spec that does not', async () => {
  const page = await specsPage('full', (e) => { e.nodes['S2-P'].status = 'FAILED'; });
  page.$('[data-act="filter"]').click();
  const box = page.$('[data-fk="st:failed"]');
  box.checked = true;
  box.dispatchEvent(new page.window.Event('change'));
  assert.ok(ids(page).includes('S2-P'));
});

test('a spec with no landed state lists before one that is', async () => {
  const page = await specsPage('full', (e) => { e.meta.specs = ['OLD', 'S1']; });
  assert.deepEqual(ids(page), ['S1', 'S1-P1', 'S1-P2', 'S1-P3', 'OLD']);
});

test('the view holds no text but node data and the prototype labels', async () => {
  const page = await specsPage('full');
  expandAll(page);
  const { nodes: ns } = seeded('full').estate;
  const known = new Set(['Collapse all']);
  Object.values(ns).forEach((n) => known.add(n.id).add(n.title).add(n.parent ? n.id.slice(n.parent.length + 1) : n.id));
  const words = page.$$('.trow .nm span, .trow .att, .trow .prog .mono, .trow .chip, .trow .wv, .toolbar button').map((e) => e.textContent.trim()).filter(Boolean);
  assert.ok(words.length > 20);
  const labels = new Set(['Ready', 'Blocked', 'Failed', 'Done', 'Held', 'Waiting on you', 'Queued', 'Implement', 'Review', 'Fix', 'Merge', 'Investigate', 'Abandoned', 'Superseded', 'Deferred']);
  for (const w of words) assert.ok(known.has(w) || labels.has(w) || /^[\d/–,\s]+$/.test(w), w);
});

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;

async function withPage(opts, fn) {
  const page = await openPage(opts);
  try {
    await fn(page);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
}

test('the id, the title, the chips and the chevron measure as designed', async () => {
  await withPage({ variant: 'full', path: '/#/specs' }, async (page) => {
    await page.eval('(() => { SP.open = {S1: true, "S1-P1": true}; draw(); })()');
    const css = (sel, prop) => page.eval(`getComputedStyle(${q(sel)}).${prop}`);
    const id = '.trow[data-id="S1-P1-ready"] .nm .mono';
    assert.equal(await css(id, 'fontWeight'), '700');
    assert.equal(await css(id, 'fontSize'), '12.5px');
    assert.match(await css(id, 'fontFamily'), /JBM|JetBrains Mono/);
    const title = '.trow[data-id="S1-P1-ready"] .nm .sec';
    assert.equal(await css(title, 'fontSize'), '12px');
    assert.equal(await css(title, 'color'), 'rgb(89, 96, 106)');
    const [idBox, titleBox] = await Promise.all([id, title].map((s) => page.eval(`JSON.parse(JSON.stringify(${q(s)}.getBoundingClientRect()))`)));
    assert.ok(titleBox.top >= idBox.bottom - 0.5);
    const chip = '.trow[data-id="S1-P1-ready"] .chip';
    assert.equal(await css(chip, 'backgroundColor'), 'rgb(234, 246, 238)');
    assert.equal(await css(chip, 'borderColor'), 'rgb(191, 227, 203)');
    assert.equal(await css(chip, 'color'), 'rgb(30, 107, 58)');
    const blocked = '.trow[data-id="S1-P1-blocked"] .chip';
    assert.notEqual(await css(blocked, 'backgroundColor'), 'rgb(234, 246, 238)');
    assert.notEqual(await css(blocked, 'borderColor'), 'rgb(191, 227, 203)');
    assert.notEqual(await css(blocked, 'color'), 'rgb(30, 107, 58)');
    const [btn, rowBox] = await Promise.all(['.trow[data-id="S1-P1"] [data-act="tog"]', '.trow[data-id="S1-P1"]'].map((s) => page.eval(`JSON.parse(JSON.stringify(${q(s)}.getBoundingClientRect()))`)));
    assert.equal(btn.width, 36);
    assert.equal(btn.height, rowBox.height - 1);
    const seg = await page.eval(`(() => { const i = ${q('.trow[data-id="S1-P1"] .segs i')}.getBoundingClientRect(); return [i.width, i.height]; })()`);
    assert.deepEqual(seg, [4, 10]);
    const apart = await page.eval(`${q('.trow[data-id="S1-P1"] .prog .mono')}.getBoundingClientRect().right <= ${q('.trow[data-id="S1-P1"] .span')}.getBoundingClientRect().left`);
    assert.equal(apart, true, 'the count clears the wave span');
    await page.click('.trow[data-id="S1-P1"] [data-act="tog"]');
    assert.equal(await page.eval('JSON.stringify(route.item)'), undefined);
    assert.equal(await page.eval(`${q('.trow[data-id="S1-P1-ready"]')}`), null);
  });
});

test('Space and Enter on the toggle act once in a real browser and focus stays on it', async () => {
  await withPage({ variant: 'full', path: '/#/specs' }, async (page) => {
    const name = () => page.eval(`document.activeElement.getAttribute('aria-label')`);
    await page.eval(`${q('[data-act="treeall"]')}.focus()`);
    assert.equal(await name(), 'Collapse all');
    await page.key('Enter');
    assert.equal(await name(), 'Expand all');
    await page.key(' ');
    assert.equal(await name(), 'Collapse all');
    await page.key(' ');
    assert.equal(await name(), 'Expand all');
  });
});

test('long ids and titles truncate inside their column at every width', async () => {
  for (const width of [1440, 768, 375]) {
    await withPage({ variant: 'overflow', path: '/#/specs', width }, async (page) => {
      await page.eval('(() => { SP.open = {S1: true, "S1-P1": true}; draw(); })()');
      const r = await page.eval(`(() => {
        const rows = [...document.querySelectorAll('.trow')];
        const main = document.querySelector('#main').getBoundingClientRect();
        const nm = rows.map((x) => x.querySelector('.nm'));
        const long = nm.find((n) => n.textContent.includes('a-very-long'));
        return { wide: rows.filter((x) => x.scrollWidth > x.clientWidth).length, ellipsis: getComputedStyle(long.querySelector('.mono')).textOverflow, long: long.querySelector('.mono').scrollWidth > long.querySelector('.mono').clientWidth, h: [...new Set(rows.map((x) => x.getBoundingClientRect().height))], over: document.querySelector('#main').scrollWidth > main.width };
      })()`);
      assert.equal(r.wide, 0, `${width}`);
      if (width < 1440) assert.equal(r.long, true, `${width}`);
      assert.equal(r.ellipsis, 'ellipsis');
      assert.deepEqual(r.h, [52]);
      assert.equal(r.over, false, `${width}`);
    });
  }
});

test('a click on the toggle leaves no tooltip pinned to the replaced button', async () => {
  await withPage({ variant: 'full', path: '/#/specs' }, async (page) => {
    await page.click('[data-act="treeall"]');
    const near = await page.eval(`(() => {
      const tip = document.getElementById('tip');
      if (!tip || tip.style.display !== 'block') return true;
      const [t, b] = [tip.getBoundingClientRect(), ${q('[data-act="treeall"]')}.getBoundingClientRect()];
      return Math.abs(t.top + t.height / 2 - (b.top + b.height / 2)) < 20 || t.top >= b.bottom;
    })()`);
    assert.equal(near, true, 'a tip shows beside the live button or not at all');
  });
});
