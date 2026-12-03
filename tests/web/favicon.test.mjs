import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const LAYERS = '<rect width="24" height="24" rx="5" fill="#fff"/><g transform="translate(2.6 2.6) scale(.78)" fill="none" stroke="#1E5BD6" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></g>';
const svg = (dot) => `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">${LAYERS}${dot ? '<circle cx="18.2" cy="5.8" r="5.8" fill="#C4291C" stroke="#fff" stroke-width="1.4"/>' : ''}</svg>`;
const PLAIN = svg(false);
const DOTTED = svg(true);

const icon = (page) => decodeURIComponent(page.$('#fav').getAttribute('href').replace('data:image/svg+xml,', ''));
const column = (page) => page.$$('[data-col="waiting"] .card').length;

function live() {
  const page = loadPage({ url: '/now' });
  page.socket.open();
  page.socket.message({ type: 'snapshot', re: 1, hash: 'h0', estate: seeded('empty').estate, windows: {}, bodies: {} });
  let n = 0;
  const update = (...items) => page.socket.message({ type: 'update', re: null, hash: `h${++n}`, items });
  return { page, update };
}

const full = () => seeded('full').estate;
const openDecision = () => full().decisions.find((d) => d.state === 'open');
// Every node and run of the full estate except the other waiting node's, which is made ready.
const nodeItems = (id) => {
  const other = id === 'S1-P1-held' ? 'S1-P1-failing' : 'S1-P1-held';
  return [
    ...Object.values(full().nodes).map((node) => ({ op: 'node', node: node.id === other ? { ...node, status: 'READY', sched: [] } : node })),
    ...full().runs.filter((r) => r.node !== other).map((run) => ({ op: 'run', run })),
  ];
};

test('the served page carries the plain icon before any script draws', () => {
  assert.equal(icon(loadPage({ url: '/now' })), PLAIN);
});

test('with nothing waiting the first draw leaves the plain icon', () => {
  const { page } = live();
  assert.equal(column(page), 0);
  assert.equal(icon(page), PLAIN);
});

test('an update that opens a decision dots the icon and one that answers it clears the dot', () => {
  const { page, update } = live();
  const d = openDecision();
  update({ op: 'decision', decision: d });
  assert.equal(icon(page), DOTTED);
  update({ op: 'decision', decision: { ...d, state: 'answered' } });
  assert.equal(icon(page), PLAIN);
});

test('a held node and a failed node each dot the icon', () => {
  for (const id of ['S1-P1-held', 'S1-P1-failing']) {
    const { page, update } = live();
    update(...nodeItems(id));
    assert.equal(column(page), 1, id);
    assert.equal(icon(page), DOTTED, id);
  }
});

test('the column and the icon read one function', () => {
  const { page, update } = live();
  update({ op: 'decision', decision: openDecision() });
  assert.equal(column(page), 1);
  assert.equal(icon(page), DOTTED);
  page.run('waitingItems = () => []; draw()');
  assert.equal(column(page), 0);
  assert.equal(icon(page), PLAIN);
});

test('a set that grew while the tab was hidden keeps the dot after it empties, until the tab is shown', () => {
  const { page, update } = live();
  const d = openDecision();
  page.setHidden(true);
  update({ op: 'decision', decision: d });
  update({ op: 'decision', decision: { ...d, state: 'answered' } });
  assert.equal(icon(page), DOTTED);
  page.setHidden(false);
  assert.equal(icon(page), PLAIN);
});

test('a set that only shrank while the tab was hidden does not keep the dot', () => {
  const { page, update } = live();
  const d = openDecision();
  update({ op: 'decision', decision: d });
  page.setHidden(true);
  update({ op: 'decision', decision: { ...d, state: 'answered' } });
  assert.equal(icon(page), PLAIN);
});

test('the href is written only when the dot changes', () => {
  const { page, update } = live();
  const link = page.$('#fav');
  let writes = 0;
  Object.defineProperty(link, 'href', { get: () => link.getAttribute('href'), set: (v) => { writes++; link.setAttribute('href', v); } });
  const d = openDecision();
  update({ op: 'decision', decision: d });
  update({ op: 'decision', decision: { ...d, question: 'again' } });
  page.run('draw()');
  assert.equal(writes, 1);
});

test('an export of the full estate shows the dot and one of the empty estate shows none', () => {
  const dotted = loadPage({ url: '/export.html#/now', beforeScripts: (w) => { w.STATIC_DATA = seeded('full'); } });
  assert.equal(icon(dotted), DOTTED);
  const plain = loadPage({ url: '/export.html#/now', beforeScripts: (w) => { w.STATIC_DATA = seeded('empty'); } });
  assert.equal(icon(plain), PLAIN);
});
