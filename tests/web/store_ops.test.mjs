import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { loadPage } from './dom.mjs';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/landing.json', import.meta.url), 'utf8'));
const NOW = fixture.now;

const landing = (id, startedAt, extra = {}) => ({ ...fixture.landing, id, started_at: startedAt, ...extra });

const snapshot = (landings = []) => ({
  type: 'snapshot',
  re: 1,
  hash: 'h0',
  estate: { meta: { estate: 'e', now: NOW, hash: 'h0', specs: ['S'] }, nodes: {}, runs: [], decisions: [], ...(landings && { landings }) },
  windows: { timeline: { events: [], total: 0 } },
  bodies: {},
});

const update = (...items) => ({ type: 'update', re: null, hash: 'h9', items });

function started(landings) {
  const page = loadPage({
    url: '/now',
    beforeScripts(w) {
      w.setTimeout = () => 0;
      w.setInterval = () => 0;
    },
  });
  page.run('renderNow = () => {}; globalThis.calls = 0; store.on(() => { calls += 1; });');
  page.socket.open();
  page.socket.message(snapshot(landings));
  page.run('calls = 0');
  const get = (expr) => JSON.parse(page.run(`JSON.stringify(${expr})`) ?? 'null');
  return { page, socket: page.socket, get, calls: () => get('calls') };
}

function quietly(fn) {
  const errors = [];
  const log = console.error;
  console.error = (e) => errors.push(e);
  try {
    fn();
  } finally {
    console.error = log;
  }
  return errors;
}

test('a frame from another build reloads the page once and applies nothing', () => {
  const { page, socket, get, calls } = started();
  const before = get('store.estate');
  socket.message({ ...update({ op: 'landing', landing: landing('land-a', '2026-01-01T02:00:00Z') }, { op: 'meta', meta: { estate: 'other' } }), bundle: 'another-build' });
  socket.message({ ...snapshot([landing('land-z', '2026-01-01T03:00:00Z')]), bundle: 'another-build' });
  assert.equal(page.window.location.reloads, 1);
  assert.deepEqual(get('store.estate'), before);
  assert.equal(calls(), 0);
});

test('an op the page has no handler for on a matching build throws and resubscribes once with reset', () => {
  const { socket } = started();
  const sent = socket.sent.length;
  const errors = quietly(() => socket.message(update({ op: 'unheard-of' })));
  assert.equal(errors.length, 1);
  assert.match(String(errors[0]), /no handler for op unheard-of/);
  assert.equal(socket.sent.length, sent + 1);
  assert.equal(socket.sent.at(-1).reset, true);
});

test('a landing op that throws resubscribes once with reset', () => {
  const { socket, get } = started(null);
  const sent = socket.sent.length;
  const errors = quietly(() => socket.message(update({ op: 'landing', landing: landing('land-a', '2026-01-01T02:00:00Z') })));
  assert.equal(errors.length, 1);
  assert.equal(socket.sent.length, sent + 1);
  assert.equal(socket.sent.at(-1).reset, true);
  assert.equal(get('store.estate.landings'), null);
});

test('a landing op upserts by start then id, replaces in place, and a drop removes it', () => {
  const { socket, get } = started();
  socket.message(update(
    { op: 'landing', landing: landing('land-b', '2026-01-01T02:00:00Z') },
    { op: 'landing', landing: landing('land-c', '2026-01-01T01:00:00Z') },
    { op: 'landing', landing: landing('land-a', '2026-01-01T02:00:00Z') },
  ));
  assert.deepEqual(get('store.estate.landings.map((x) => x.id)'), ['land-c', 'land-a', 'land-b']);
  socket.message(update({ op: 'landing', landing: landing('land-a', '2026-01-01T02:00:00Z', { state: 'own_defect' }) }));
  assert.deepEqual(get('store.estate.landings.map((x) => x.state)'), ['succeeded', 'own_defect', 'succeeded']);
  assert.deepEqual(get('store.estate.landings[1].phases'), fixture.landing.phases);
  socket.message(update({ op: 'drop', kind: 'landing', id: 'land-c' }));
  assert.deepEqual(get('store.estate.landings.map((x) => x.id)'), ['land-a', 'land-b']);
});
