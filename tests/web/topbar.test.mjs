import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './dom.mjs';
import { openPage } from './browser.mjs';
import { seeded } from './seeded.mjs';

const NAV = ['Now', 'Decisions', 'Specs', 'Map', 'Stats', 'Timeline'];

async function withPage(opts, fn) {
  const page = await openPage(opts);
  try { return await fn(page); } finally { await page.close(); }
}

const top = (page) => page.eval(`(() => {
  const t = document.getElementById('top');
  return {
    text: t.textContent.replace(/\\s+/g, ' ').trim(),
    estate: t.querySelector('#estate').textContent,
    nav: [...t.querySelectorAll('#nav button')].map((b) => b.textContent.trim().replace(/^\\d+/, '')),
    on: [...t.querySelectorAll('#nav button')].filter((b) => b.classList.contains('on')).map((b) => b.dataset.view),
    views: [...t.querySelectorAll('#nav button')].map((b) => b.dataset.view),
    icons: [...t.querySelectorAll('#nav button')].map((b) => b.querySelectorAll('svg.i').length),
    count: [...t.querySelectorAll('#nav button')].map((b) => b.querySelector('.cnt')?.textContent ?? null),
    ruler: [...t.querySelectorAll('.ruler .mono')].map((m) => m.textContent),
    segs: t.querySelectorAll('.segs i').length,
    filled: t.querySelectorAll('.segs i.f').length,
    offline: Boolean(t.querySelector('.offline')),
    title: document.title,
  };
})()`);

test('the default top bar holds the estate name, the nav in order with the open count, and the ruler', async () => {
  const { estate } = seeded('full');
  const open = estate.decisions.filter((d) => d.state === 'open').length;
  assert.ok(open > 0 && estate.meta.wave > 0 && estate.meta.total > 0);
  await withPage({ variant: 'full' }, async (page) => {
    const t = await top(page);
    assert.equal(t.estate, estate.meta.estate);
    assert.deepEqual(t.nav, NAV);
    assert.deepEqual(t.views, NAV.map((n) => n.toLowerCase()));
    assert.deepEqual(t.on, ['now']);
    assert.deepEqual(t.icons, [1, 0, 1, 1, 1, 1]);
    assert.deepEqual(t.count, [null, String(open), null, null, null, null]);
    assert.deepEqual(t.ruler, ['slots 37', `wave ${estate.meta.wave} / ${estate.meta.total}`]);
    assert.equal(t.segs, 20);
    assert.equal(t.filled, Math.floor((estate.meta.wave / estate.meta.total) * 20));
    assert.equal(t.text, `${estate.meta.estate} Now${open}Decisions ${NAV.slice(2).join(' ')} ${t.ruler.join('')}`);
    assert.equal(t.offline, false);
    assert.equal(t.title, estate.meta.estate);
    assert.deepEqual(page.errors, []);
  });
});

test('the empty estate shows no count, the help glyph in place of it, and an empty ruler', async () => {
  const { estate } = seeded('empty');
  await withPage({ variant: 'empty' }, async (page) => {
    const t = await top(page);
    assert.deepEqual(t.count, [null, null, null, null, null, null]);
    assert.deepEqual(t.icons, [1, 1, 1, 1, 1, 1]);
    assert.deepEqual(t.ruler, ['slots 10', `wave ${estate.meta.wave} / ${estate.meta.total}`]);
    assert.equal(t.filled, estate.meta.total ? Math.floor((estate.meta.wave / estate.meta.total) * 20) : 0);
    assert.equal(t.text, `${estate.meta.estate} ${NAV.join(' ')} ${t.ruler.join('')}`);
    assert.deepEqual(page.errors, []);
  });
});

test('the ruler segments show above 1100 px only and the ruler stays one line at each width', async () => {
  await withPage({ variant: 'full', width: 1101 }, async (page) => {
    for (const [width, shown] of [[1101, true], [1100, false], [375, false]]) {
      await page.resize(width, 900);
      const m = await page.eval(`(() => {
        const r = document.querySelector('.ruler');
        const segs = getComputedStyle(document.querySelector('.segs')).display;
        return { segs, overflow: r.scrollWidth - r.clientWidth, height: r.getBoundingClientRect().height, line: r.querySelector('.mono').getBoundingClientRect().height, spans: [...r.querySelectorAll('.mono')].map((m) => m.textContent.split(' ')[0]) };
      })()`);
      assert.deepEqual(m.spans, ['slots', 'wave'], `${width}: both spans shown`);
      assert.equal(m.segs !== 'none', shown, `${width}: segments ${m.segs}`);
      assert.ok(m.overflow <= 0, `${width}: ruler squeezed by ${m.overflow}px`);
      assert.ok(m.height <= m.line + 1, `${width}: ruler ${m.height}px high for a ${m.line}px line`);
    }
  });
});

// A live page: the FakeSocket is the server, so closing it takes the page offline.
function live() {
  const page = loadPage({ url: '/now' });
  const { estate } = seeded('full');
  page.socket.open();
  page.socket.message({ type: 'snapshot', re: 1, hash: estate.meta.hash, estate, windows: {}, bodies: {} });
  const offline = () => page.$('#top .offline');
  return { page, offline };
}

test('offline shows the icon with the last update time on hover and focus, and it goes when the socket is back', () => {
  const { page, offline } = live();
  assert.equal(offline(), null);
  page.socket.close();
  const icon = offline();
  assert.ok(icon);
  assert.equal(icon.getAttribute('aria-label'), 'Offline');
  const at = page.run('store.lastUpdate');
  const [h, m, s] = [new Date(at).getHours(), new Date(at).getMinutes(), new Date(at).getSeconds()].map((n) => String(n).padStart(2, '0'));
  assert.equal(icon.getAttribute('data-tip'), `last update ${h}:${m}:${s}`);
  assert.equal(icon.getAttribute('tabindex'), '0');
  assert.equal(page.$('#top').textContent.includes('Offline'), false);
  page.socket.open();
  assert.ok(offline(), 'the icon stays until the first update after the reconnect');
  const { estate } = seeded('full');
  page.socket.message({ type: 'snapshot', re: 2, hash: estate.meta.hash, estate, windows: {}, bodies: {} });
  assert.equal(offline(), null);
});

test('the tip shows the time of the update the store last applied', () => {
  const page = loadPage({ url: '/now' });
  page.socket.open();
  page.socket.message({ type: 'snapshot', re: 1, hash: 'h', estate: { meta: { estate: 'e', wave: 1, total: 2 }, nodes: {}, runs: [], decisions: [] }, windows: {}, bodies: {} });
  page.socket.close();
  assert.equal(page.$('#top .offline').getAttribute('data-tip'), `last update ${page.run('clock(store.lastUpdate)')}`);
});

test('a page with no update yet shows its icon with the placeholder tip', () => {
  const page = loadPage({ url: '/now' });
  page.run(`store.estate = { meta: { estate: 'e', wave: 1, total: 2 }, nodes: {}, runs: [], decisions: [] }; draw()`);
  assert.equal(page.$('#top .offline').getAttribute('data-tip'), 'no update yet');
});

test('an export has no socket to lose, so its top bar is never offline', () => {
  const page = loadPage({ url: '/export.html#/now', beforeScripts: (w) => { w.STATIC_DATA = seeded('empty'); } });
  assert.equal(page.$('#top .offline'), null);
  assert.equal(page.$('#top .ruler .mono').textContent, 'slots 10');
  assert.equal(page.$('#estate').textContent, seeded('empty').estate.meta.estate);
});

test('every store update redraws the view, the panel and the top bar', () => {
  const { page } = live();
  page.run(`globalThis.log = [];
    renderNow = () => log.push('view'); renderPanel = () => log.push('panel');`);
  page.socket.message({ type: 'update', re: null, hash: 'h2', items: [{ op: 'meta', meta: { ...JSON.parse(page.run('JSON.stringify(store.estate.meta)')), wave: 3, total: 4, slots: 12 } }] });
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(log)')), ['view', 'panel']);
  assert.deepEqual([...page.document.querySelectorAll('#top .ruler .mono')].map((m) => m.textContent), ['slots 12', 'wave 3 / 4']);
});

test('a document with no meta.slots draws no slots span', () => {
  const page = loadPage({ url: '/now' });
  page.socket.open();
  page.socket.message({ type: 'snapshot', re: 1, hash: 'h', estate: { meta: { estate: 'e', wave: 3, total: 4 }, nodes: {}, runs: [], decisions: [] }, windows: {}, bodies: {} });
  assert.deepEqual([...page.document.querySelectorAll('#top .ruler .mono')].map((m) => m.textContent), ['wave 3 / 4']);
});

test('a field being typed into keeps its value, selection and focus across a store update', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.eval(`renderNow = (root) => { root.innerHTML = '<div><input id="f" value=""><textarea id="g"></textarea></div>'; };
      go(); (async () => {})()`);
    await page.eval(`(() => { const f = document.getElementById('f'); f.focus(); f.value = 'hello world'; f.setSelectionRange(2, 7); })()`);
    await page.eval(`store.setWindow('item', {}); new Promise((r) => setTimeout(r, 50))`);
    const kept = await page.eval(`(() => { const f = document.getElementById('f'); return { value: f.value, focused: document.activeElement === f, start: f.selectionStart, end: f.selectionEnd }; })()`);
    assert.deepEqual(kept, { value: 'hello world', focused: true, start: 2, end: 7 });
    await page.eval(`(() => { const g = document.getElementById('g'); g.focus(); g.value = 'two'; })()`);
    await page.eval(`store.setWindow('item', {}); new Promise((r) => setTimeout(r, 50))`);
    assert.deepEqual(await page.eval(`({ f: document.getElementById('f').value, g: document.getElementById('g').value, on: document.activeElement.id })`), { f: '', g: 'two', on: 'g' });
  });
});

test('a checkbox keeps its checked state and focus across a store update', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.eval(`renderNow = (root) => { root.innerHTML = '<input type="checkbox" id="c">'; }; go();
      document.getElementById('c').focus(); document.getElementById('c').checked = true; store.setWindow('item', {}); new Promise((r) => setTimeout(r, 50))`);
    assert.deepEqual(await page.eval(`({ checked: document.getElementById('c').checked, on: document.activeElement.id })`), { checked: true, on: 'c' });
    assert.deepEqual(page.errors, []);
  });
});

test('a focused field whose place a redraw gives to another element takes no value and no error', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.eval(`renderNow = (root) => { root.innerHTML = globalThis.next ?? '<input id="f">'; }; go();
      document.getElementById('f').focus(); document.getElementById('f').value = 'typed'; globalThis.next = '<p id="p">x</p>'; store.setWindow('item', {}); new Promise((r) => setTimeout(r, 50))`);
    assert.equal(await page.eval(`document.getElementById('p').value`), undefined);
    assert.deepEqual(page.errors, []);
  });
});

test('every nav entry takes Tab in order, Enter opens its view, and focus stays on it', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    await page.eval(`document.querySelector('#estate').setAttribute('tabindex', '-1'); document.querySelector('#estate').focus()`);
    for (const view of ['now', 'decisions', 'specs', 'map', 'stats', 'timeline']) {
      await page.key('Tab');
      assert.equal(await page.eval(`document.activeElement.dataset.view`), view);
      await page.key('Enter');
      assert.equal(await page.eval(`location.hash.split('?')[0]`), `#/${view}`);
      assert.equal(await page.eval(`document.activeElement.dataset.view`), view, `focus left ${view}`);
      assert.equal(await page.eval(`document.activeElement.getAttribute('aria-current')`), 'page');
      assert.deepEqual((await top(page)).on, [view]);
    }
    assert.deepEqual(page.errors, []);
  });
});

test('a live page on an item link draws nothing until the first snapshot, then the item', () => {
  const page = loadPage({ url: '/now?item=S1-P1-landed' });
  page.run(`globalThis.calls = []; renderNow = () => calls.push('view'); renderPanel = () => calls.push('panel'); draw()`);
  assert.equal(page.run('calls.join()'), '');
  assert.equal(page.$('#top').innerHTML, '');
  const { estate } = seeded('full');
  page.socket.open();
  page.socket.message({ type: 'snapshot', re: 1, hash: estate.meta.hash, estate, windows: {}, bodies: {} });
  assert.equal(page.run('calls.join()'), 'view,panel');
  assert.equal(page.run('route.item'), 'S1-P1-landed');
});
