import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const EMPTY_ESTATE = seeded('empty').estate;

const VIEW_FUNCTIONS = {
  now: 'renderNow',
  decisions: 'renderDecisions',
  specs: 'renderSpecs',
  map: 'renderMap',
  stats: 'renderStats',
  timeline: 'renderTimeline',
};

// Replaces each view function with a recorder after the page loaded, so a later route's draw
// shows which one main.js called.
function spy(page) {
  page.run(`globalThis.drawn = [];
    for (const name of ${JSON.stringify(Object.values(VIEW_FUNCTIONS))}) {
      globalThis[name] = (root) => globalThis.drawn.push(name);
    }`);
  return () => JSON.parse(page.run('JSON.stringify(globalThis.drawn.splice(0))'));
}

// A page whose store already holds a whole estate, so draw() runs the view and the panel.
function loadDrawn(url) {
  const page = loadPage({ url });
  page.run(`store.estate = ${JSON.stringify(EMPTY_ESTATE)}`);
  return page;
}

function link(page, view) {
  const a = page.document.createElement('a');
  a.setAttribute('href', `/${view}`);
  a.setAttribute('data-view', view);
  page.$('#top').appendChild(a);
  return a;
}

test('every client global the contract names is defined after the page loads', () => {
  const page = loadPage({ url: '/now' });
  for (const name of [...Object.values(VIEW_FUNCTIONS), 'renderPanel']) {
    assert.equal(page.run(`typeof ${name}`), 'function', name);
  }
  assert.equal(page.run('typeof PANEL_ITEMS'), 'object');
  assert.equal(page.run('typeof go'), 'function');
});

for (const [view, fn] of Object.entries(VIEW_FUNCTIONS)) {
  test(`the ${view} path draws ${fn} alone`, () => {
    const page = loadDrawn(`/${view}`);
    const drawn = spy(page);
    page.run('go()');
    assert.deepEqual(drawn(), [fn]);
  });
}

test('the root path draws Now and an unknown path falls back to it', () => {
  for (const url of ['/', '/nope']) {
    const page = loadPage({ url });
    assert.equal(page.run('route.view'), 'now', url);
    assert.equal(page.window.location.pathname, '/now', url);
  }
});

test('a nav link calls go, which pushes /{view} and draws the view', () => {
  const page = loadDrawn('/now');
  const drawn = spy(page);
  const before = page.window.history.length;
  link(page, 'decisions').click();
  assert.equal(page.window.location.pathname, '/decisions');
  assert.equal(page.window.location.search, '');
  assert.equal(page.window.history.length, before + 1);
  assert.deepEqual(drawn(), ['renderDecisions']);
});

test('go writes item and tab into the query, and back() redraws the previous view with its item and tab', () => {
  const page = loadPage({ url: '/specs' });
  page.run(`store.estate = ${JSON.stringify(EMPTY_ESTATE)}; go({ item: 'S1-P1', tab: 'notes' })`);
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(route)')), { view: 'specs', item: 'S1-P1', tab: 'notes' });
  const drawn = spy(page);
  page.run("go({ item: 'S1-P1-T1', tab: 'steps' })");
  assert.equal(page.window.location.pathname + page.window.location.search, '/specs?item=S1-P1-T1&tab=steps');
  drawn();
  page.run("go({ view: 'map' })");
  assert.equal(page.window.location.pathname + page.window.location.search, '/map');
  assert.deepEqual(drawn(), ['renderMap']);
  page.window.history.back();
  assert.equal(page.window.location.pathname + page.window.location.search, '/specs?item=S1-P1-T1&tab=steps');
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(route)')), { view: 'specs', item: 'S1-P1-T1', tab: 'steps' });
  assert.deepEqual(drawn(), ['renderSpecs']);
});

test('changing the view drops item and tab, and the same view keeps them until cleared', () => {
  const page = loadPage({ url: '/now' });
  page.run(`store.estate = ${JSON.stringify(EMPTY_ESTATE)}; go({ item: 'T1', tab: 'steps' })`);
  page.run("go({ tab: 'notes' })");
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(route)')), { view: 'now', item: 'T1', tab: 'notes' });
  page.run('go({ item: null })');
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(route)')), { view: 'now', tab: 'notes' });
  page.run("go({ item: 'T2', tab: 'steps' })");
  page.run("go({ view: 'decisions' })");
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(route)')), { view: 'decisions' });
  assert.equal(page.window.location.search, '');
});

test('under STATIC_DATA the route lives in the hash and the path never changes', () => {
  const page = loadPage({
    url: '/export.html#/timeline?item=E1&tab=raw',
    beforeScripts: (w) => { w.STATIC_DATA = { estate: EMPTY_ESTATE, events: { events: [], total: 0 }, bodies: {} }; },
  });
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(route)')), { view: 'timeline', item: 'E1', tab: 'raw' });
  const drawn = spy(page);
  page.run("go({ view: 'stats' })");
  assert.equal(page.window.location.pathname, '/export.html');
  assert.equal(page.window.location.hash, '#/stats');
  assert.deepEqual(drawn(), ['renderStats']);
  page.run("go({ item: 'X', tab: 'y' })");
  assert.equal(page.window.location.hash, '#/stats?item=X&tab=y');
  page.window.history.back();
  assert.equal(page.window.location.hash, '#/stats');
  assert.deepEqual(drawn().at(-1), 'renderStats');
});

test('a draw empties the main region and then draws the panel', () => {
  const page = loadDrawn('/now');
  page.run(`globalThis.renderNow = () => {}; globalThis.panelDrawn = 0; globalThis.renderPanel = () => { globalThis.panelDrawn += 1; };`);
  const main = page.$('#main');
  main.appendChild(page.document.createElement('p'));
  page.run('go()');
  assert.equal(main.childNodes.length, 0);
  assert.equal(page.run('globalThis.panelDrawn'), 1);
});

test('a go that changes nothing pushes no history entry', () => {
  const page = loadPage({ url: '/specs' });
  page.run(`store.estate = ${JSON.stringify(EMPTY_ESTATE)}; go({ item: 'T1' })`);
  const before = page.window.history.length;
  page.run('go()');
  page.run("go({ item: 'T1' })");
  assert.equal(page.window.history.length, before);
});

test('a click that is not a plain primary click on a nav link is left to the browser', () => {
  const page = loadPage({ url: '/now' });
  const a = link(page, 'decisions');
  const before = page.window.history.length;
  for (const init of [{ metaKey: true }, { ctrlKey: true }, { shiftKey: true }]) {
    const event = new page.window.Event('click', init);
    a.dispatchEvent(event);
    assert.equal(event.defaultPrevented, false, JSON.stringify(init));
  }
  a.addEventListener('click', (event) => event.preventDefault());
  a.dispatchEvent(new page.window.Event('click'));
  assert.equal(page.window.location.pathname, '/now');
  assert.equal(page.window.history.length, before);
});

test('a plain click on a nav link is taken over, and a click elsewhere is ignored', () => {
  const page = loadPage({ url: '/now' });
  const event = new page.window.Event('click');
  link(page, 'stats').dispatchEvent(event);
  assert.equal(event.defaultPrevented, true);
  assert.equal(page.window.location.pathname, '/stats');
  const other = new page.window.Event('click');
  page.$('#main').dispatchEvent(other);
  assert.equal(other.defaultPrevented, false);
  assert.equal(page.window.location.pathname, '/stats');
});
