import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage, jsonResponse } from './dom.mjs';
import { recorded } from './estates.mjs';

let produced = null;

// The real LiveHub's frames over real CLI writes (`live_frames.py`), cached by the seed cache.
function liveFrames() {
  produced ??= recorded('live_frames.py');
  return produced;
}

// The page with its socket, every fetch with its options, every browser notification, every
// refusal toast and every store.on call recorded. `timers` holds the store's setTimeout calls
// instead of running them.
function open({ answer, staticData, permission = 'granted', grant = 'granted' } = {}) {
  const rec = { fetches: [], notes: [], asked: 0, sockets: 0, timers: [] };
  const page = loadPage({
    url: '/now',
    fetch: async (url, opts) => {
      rec.fetches.push({ url, ...opts });
      return answer?.(url, opts);
    },
    beforeScripts(w) {
      w.Notification = class {
        static permission = permission;
        static async requestPermission() {
          rec.asked += 1;
          return grant;
        }
        constructor(title, { body }) {
          rec.notes.push([title, body]);
        }
      };
      const Socket = w.WebSocket;
      w.WebSocket = class extends Socket {
        constructor(url) {
          super(url);
          rec.sockets += 1;
          rec.socket = this;
        }
      };
      w.setTimeout = (fn, ms) => rec.timers.push({ fn, ms });
      if (staticData) w.STATIC_DATA = staticData;
    },
  });
  page.run('renderNow = () => {};');
  page.run('globalThis.toasts = []; refusalToast = (detail) => toasts.push(detail);');
  page.run('globalThis.calls = 0; store.on(() => { calls += 1; });');
  const get = (expr) => JSON.parse(page.run(`JSON.stringify(${expr})`) ?? 'null');
  return { page, rec, get, toasts: () => get('toasts'), calls: () => get('calls') };
}

const clone = (x) => JSON.parse(JSON.stringify(x));

const node = (id, extra = {}) => ({ id, kind: 'task', title: id, status: 'READY', sched: [], deps: [], target: 'S1', ...extra });
const run = (id, start, extra = {}) => ({ id, node: 'S1-P1-a', step: 'implement', start, outcome: 'running', ...extra });
const decision = (id, raised, extra = {}) => ({ id, question: `${id}?`, state: 'open', raised, spec: 'S1', holds: [], ...extra });

function snapshot(extra = {}) {
  return {
    type: 'snapshot',
    re: 1,
    hash: 'h0',
    estate: {
      meta: { estate: 'e', now: '2026-01-01T00:00:00+00:00', hash: 'h0', specs: ['S1'] },
      nodes: { 'S1-P1-a': node('S1-P1-a'), 'S1-P1-b': node('S1-P1-b') },
      runs: [run('h1', '2026-01-01T00:00:00+00:00')],
      decisions: [decision('decision-a', '2026-01-01T00:00:00+00:00')],
      landings: [],
    },
    windows: { timeline: { events: [{ id: 'h1', t: '2026-01-01T00:00:00+00:00' }], total: 1 } },
    bodies: { 'S1-P1-a': { node: { id: 'S1-P1-a' }, sections: [{ key: 'a', header: 'A', content: 'x', ordinal: 0 }] } },
    ...extra,
  };
}

// A live page holding `snapshot()`, its listener count back at zero.
function started(opts) {
  const s = open(opts);
  s.rec.socket.open();
  s.rec.socket.message(snapshot());
  s.page.run('calls = 0');
  return s;
}

const update = (...items) => ({ type: 'update', re: null, hash: 'h9', items });

test('replaying the real hub frames leaves the estate, windows and bodies a fresh snapshot carries', () => {
  const { frames, expected } = liveFrames();
  const { rec, get, calls } = open();
  rec.socket.open();
  rec.socket.sent.length = 0;
  for (const frame of frames) rec.socket.message(frame);
  assert.deepEqual(get('store.estate'), expected.estate);
  assert.deepEqual(get('store.windows'), expected.windows);
  for (const id of Object.keys(expected.bodies)) assert.deepEqual(get(`store.body(${JSON.stringify(id)})`), expected.bodies[id], id);
  assert.equal(calls(), frames.length);
});

test('the real hub frames carry every op but drop, so each is applied from the producer', () => {
  const ops = new Set(liveFrames().frames.flatMap((f) => (f.items ?? []).map((i) => i.op)));
  assert.deepEqual([...ops].sort(), ['body', 'decision', 'event', 'meta', 'node', 'run', 'section', 'window']);
});

test('the open socket subscribes with reset, the watch and every window asked so far', () => {
  const { page, rec } = open();
  page.run("store.watch(['S1-P1-a']); store.setWindow('item', {node: 'S1-P1-a'})");
  assert.equal(rec.socket.sent.length, 0);
  assert.equal(rec.socket.url, 'ws://test/ws');
  rec.socket.open();
  assert.deepEqual(rec.socket.sent, [{ type: 'subscribe', id: 1, reset: true, watch: ['S1-P1-a'], windows: { item: { node: 'S1-P1-a' } } }]);
});

test('a snapshot replaces the estate, the windows and the watched bodies', () => {
  const { rec, get, calls } = started();
  const next = snapshot({
    estate: { meta: { hash: 'h5' }, nodes: {}, runs: [], decisions: [] },
    windows: { item: { events: [], total: 0 } },
    bodies: { 'S1-P1-b': { sections: [] } },
  });
  rec.socket.message(next);
  assert.deepEqual(get('store.estate'), next.estate);
  assert.deepEqual(get('store.windows'), next.windows);
  assert.equal(get("store.body('S1-P1-a')"), null);
  assert.deepEqual(get("store.body('S1-P1-b')"), { sections: [] });
  assert.equal(calls(), 1);
});

test('a node op replaces the node and a new one is added', () => {
  const { rec, get, calls } = started();
  rec.socket.message(update({ op: 'node', node: node('S1-P1-a', { status: 'IMPLEMENTING' }) }, { op: 'node', node: node('S1-P1-c') }));
  assert.equal(get("store.estate.nodes['S1-P1-a'].status"), 'IMPLEMENTING');
  assert.deepEqual(get("store.estate.nodes['S1-P1-c']"), node('S1-P1-c'));
  assert.equal(calls(), 1);
});

test('a run op replaces a known run in place and adds a new one in start, store and ledger id order', () => {
  const { rec, get, calls } = started();
  const t = '2026-01-01T00:00:00+00:00';
  rec.socket.message(
    update(
      { op: 'run', run: run('h10', t) },
      { op: 'run', run: run('h9', t) },
      { op: 'run', run: run('a20', t) },
      { op: 'run', run: run('h0', '2025-12-31T00:00:00+00:00') },
      { op: 'run', run: run('h1', t, { outcome: 'done' }) },
    ),
  );
  assert.deepEqual(get('store.estate.runs.map((r) => r.id)'), ['h0', 'a20', 'h1', 'h9', 'h10']);
  assert.equal(get("store.estate.runs.find((r) => r.id === 'h1').outcome"), 'done');
  assert.equal(calls(), 1);
});

test('a decision op replaces a known decision and adds a new one newest first, then by id', () => {
  const { rec, get, calls } = started();
  rec.socket.message(
    update(
      { op: 'decision', decision: decision('decision-b', '2026-01-01T00:00:00+00:00') },
      { op: 'decision', decision: decision('decision-c', '2025-01-01T00:00:00+00:00') },
      { op: 'decision', decision: decision('decision-0', '2026-03-01T00:00:00+00:00') },
      { op: 'decision', decision: decision('decision-a', '2026-01-01T00:00:00+00:00', { state: 'answered' }) },
    ),
  );
  assert.deepEqual(get('store.estate.decisions.map((d) => d.id)'), ['decision-0', 'decision-b', 'decision-a', 'decision-c']);
  assert.equal(get("store.estate.decisions.find((d) => d.id === 'decision-a').state"), 'answered');
  assert.equal(calls(), 1);
});

test('a meta op replaces meta, and every update sets the frame hash', () => {
  const { rec, get } = started();
  rec.socket.message(update({ op: 'meta', meta: { estate: 'e', specs: ['S1', 'S2'], hash: 'old' } }));
  assert.deepEqual(get('store.estate.meta'), { estate: 'e', specs: ['S1', 'S2'], hash: 'h9' });
  rec.socket.message({ ...update(), hash: 'h10' });
  assert.equal(get('store.estate.meta.hash'), 'h10');
});

for (const [kind, id, list] of [
  ['node', 'S1-P1-a', 'Object.keys(store.estate.nodes)'],
  ['run', 'h1', 'store.estate.runs.map((r) => r.id)'],
  ['decision', 'decision-a', 'store.estate.decisions.map((d) => d.id)'],
]) {
  test(`a drop of a ${kind} removes it alone`, () => {
    const { rec, get, calls } = started();
    const before = get(list);
    rec.socket.message(update({ op: 'drop', kind, id }));
    assert.deepEqual(get(list), before.filter((x) => x !== id));
    assert.ok(before.includes(id));
    assert.equal(calls(), 1);
  });
}

test('a window op replaces that window', () => {
  const { rec, get, calls } = started();
  rec.socket.message(update({ op: 'window', name: 'timeline', events: [{ id: 'h7' }], total: 9 }, { op: 'window', name: 'item', events: [], total: 0 }));
  assert.deepEqual(get('store.windows'), { timeline: { events: [{ id: 'h7' }], total: 9 }, item: { events: [], total: 0 } });
  assert.equal(calls(), 1);
});

test('an event op puts the event first in each named window and counts it', () => {
  const { rec, get, calls } = started();
  rec.socket.message(update({ op: 'window', name: 'item', events: [], total: 4 }));
  rec.socket.message(update({ op: 'event', names: ['timeline', 'item'], event: { id: 'h2' } }));
  assert.deepEqual(get('store.windows.timeline'), { events: [{ id: 'h2' }, { id: 'h1', t: '2026-01-01T00:00:00+00:00' }], total: 2 });
  assert.deepEqual(get('store.windows.item'), { events: [{ id: 'h2' }], total: 5 });
  assert.equal(calls(), 2);
});

test('an event op past 5000 events drops the oldest and still counts every one', () => {
  const { rec, get } = started();
  const events = Array.from({ length: 5000 }, (_, i) => ({ id: `h${5000 - i}` }));
  rec.socket.message(update({ op: 'window', name: 'stats', events, total: 7000 }));
  rec.socket.message(update({ op: 'event', names: ['stats'], event: { id: 'h5001' } }));
  assert.deepEqual(get('[store.windows.stats.events.length, store.windows.stats.events[0].id, store.windows.stats.events.at(-1).id, store.windows.stats.total]'), [5000, 'h5001', 'h2', 7001]);
});

test('a body op sets one part, on a body already held and on one not yet held', () => {
  const { rec, get, calls } = started();
  rec.socket.message(update({ op: 'body', id: 'S1-P1-a', part: 'lease', value: { agent: 'x' } }, { op: 'body', id: 'S1-P1-b', part: 'node', value: { id: 'S1-P1-b' } }));
  assert.deepEqual(get("store.body('S1-P1-a').lease"), { agent: 'x' });
  assert.deepEqual(get("store.body('S1-P1-a').node"), { id: 'S1-P1-a' });
  assert.deepEqual(get("store.body('S1-P1-b')"), { sections: [], node: { id: 'S1-P1-b' } });
  assert.equal(calls(), 1);
});

test('a section op adds, replaces and removes one section, kept in ordinal order', () => {
  const { rec, get, calls } = started();
  const keys = () => get("store.body('S1-P1-a').sections.map((s) => [s.key, s.content])");
  rec.socket.message(update({ op: 'section', id: 'S1-P1-a', key: 'z', section: { header: 'Z', content: 'first', ordinal: -1 } }));
  assert.deepEqual(keys(), [['z', 'first'], ['a', 'x']]);
  assert.deepEqual(get("store.body('S1-P1-a').sections[0]"), { key: 'z', header: 'Z', content: 'first', ordinal: -1 });
  rec.socket.message(update({ op: 'section', id: 'S1-P1-a', key: 'a', section: { header: 'A', content: 'y', ordinal: 0 } }));
  assert.deepEqual(keys(), [['z', 'first'], ['a', 'y']]);
  rec.socket.message(update({ op: 'section', id: 'S1-P1-a', key: 'z', section: null }));
  assert.deepEqual(keys(), [['a', 'y']]);
  rec.socket.message(update({ op: 'section', id: 'S1-P1-b', key: 'n', section: { header: 'N', content: 'n', ordinal: 0 } }));
  assert.deepEqual(get("store.body('S1-P1-b')"), { sections: [{ key: 'n', header: 'N', content: 'n', ordinal: 0 }] });
  assert.equal(calls(), 4);
});

test('a frame of another type changes nothing and calls no listener', () => {
  const { page, rec, get, calls } = started();
  page.run('Date.now = () => 111');
  rec.socket.message(update());
  rec.socket.message({ type: 'error', re: 3, detail: 'unknown frame type' });
  assert.equal(get('store.lastUpdate'), 111);
  assert.equal(calls(), 1);
});

test('an error frame asks the subscribe again, whole, after the first backoff', () => {
  const { rec, calls } = started();
  const sent = rec.socket.sent.length;
  rec.socket.message({ type: 'error', re: 1, detail: 'the estate is not built yet' });
  assert.equal(calls(), 0);
  const { fn, ms } = rec.timers.pop();
  assert.equal(ms, 1000);
  fn();
  assert.equal(rec.socket.sent.length, sent + 1);
  assert.equal(rec.socket.sent.at(-1).reset, true);
  rec.socket.message({ type: 'error', re: 2, detail: 'the server failed to answer the subscribe' });
  assert.equal(rec.timers.pop().ms, 2000);
  rec.socket.message(snapshot());
  rec.socket.message({ type: 'error', re: 3, detail: 'the server failed to answer the subscribe' });
  assert.equal(rec.timers.pop().ms, 1000);
});

test('lastUpdate is the time of the last frame applied', () => {
  const { page, rec, get } = open();
  assert.equal(get('store.lastUpdate'), null);
  page.run('Date.now = () => 1000');
  rec.socket.open();
  rec.socket.message(snapshot());
  assert.equal(get('store.lastUpdate'), 1000);
  page.run('Date.now = () => 2000');
  rec.socket.message(update());
  assert.equal(get('store.lastUpdate'), 2000);
});

test('a closed socket goes offline, reconnects on a doubling backoff capped at 30 s, and resubscribes whole', () => {
  const { page, rec, get, calls } = open();
  page.run("store.watch(['S1-P1-a']); store.setWindow('timeline', {}); store.setWindow('item', {node: 'S1-P1-a'})");
  rec.socket.open();
  assert.equal(get('store.online'), true);
  const delays = [];
  for (let i = 0; i < 7; i++) {
    rec.socket.close();
    assert.equal(get('store.online'), false);
    const { fn, ms } = rec.timers.pop();
    delays.push(ms);
    fn();
  }
  assert.deepEqual(delays, [1000, 2000, 4000, 8000, 16000, 30000, 30000]);
  assert.equal(rec.sockets, 8);
  assert.equal(calls(), 7);
  rec.socket.open();
  assert.equal(get('store.online'), true);
  assert.deepEqual(rec.socket.sent, [
    { type: 'subscribe', id: 2, reset: true, watch: ['S1-P1-a'], windows: { timeline: {}, item: { node: 'S1-P1-a' } } },
  ]);
  rec.socket.close();
  assert.equal(rec.timers.pop().ms, 1000);
});

test('watch takes 200 ids, refuses 201, sends the new watch and drops the bodies it no longer names', () => {
  const { page, rec, get } = started();
  const ids = Array.from({ length: 200 }, (_, i) => `n${i}`);
  assert.throws(() => page.run(`store.watch(${JSON.stringify([...ids, 'n200'])})`), /at most 200/);
  assert.equal(rec.socket.sent.length, 1);
  page.run(`store.watch(${JSON.stringify(ids)})`);
  assert.deepEqual(rec.socket.sent.at(-1), { type: 'subscribe', id: 2, reset: false, watch: ids, windows: {} });
  assert.equal(get("store.body('S1-P1-a')"), null);
});

test('setWindow takes timeline and item and refuses any other name', () => {
  const { page, rec } = started();
  for (const name of ['timeline', 'item']) page.run(`store.setWindow('${name}', {node: '${name}'})`);
  assert.deepEqual(rec.socket.sent.at(-1).windows, { timeline: { node: 'timeline' }, item: { node: 'item' } });
  assert.equal(rec.socket.sent.at(-1).reset, false);
  for (const name of ['stats', 'spare', 'other']) assert.throws(() => page.run(`store.setWindow('${name}', {})`), new RegExp(`no window named ${name}`));
  assert.equal(rec.socket.sent.length, 3);
});

test('store.event answers from a loaded window without a fetch, and otherwise asks /api/events?id=', async () => {
  const { page, rec, get } = started({ answer: (url) => (url === '/api/events?id=h4' ? jsonResponse(200, { id: 'h4', t: 'x' }) : undefined) });
  rec.socket.message(update({ op: 'window', name: 'item', events: [{ id: 'h3', title: 'in item' }], total: 1 }));
  assert.deepEqual(clone(await page.run("store.event('h3')")), { id: 'h3', title: 'in item' });
  assert.deepEqual(clone(await page.run("store.event('h1')")), { id: 'h1', t: '2026-01-01T00:00:00+00:00' });
  assert.equal(rec.fetches.length, 0);
  assert.deepEqual(clone(await page.run("store.event('h4')")), { id: 'h4', t: 'x' });
  assert.deepEqual(rec.fetches.map((f) => f.url), ['/api/events?id=h4']);
  assert.equal(await page.run("store.event('a&b')"), null);
  assert.equal(rec.fetches.at(-1).url, '/api/events?id=a%26b');
  assert.equal(get('toasts').length, 0);
});

const WRITES = [
  ["store.answer('decision-a', {option: 'x', text: 't', rationale: 'r'})", 'POST', '/api/decisions/decision-a/answer', { option: 'x', text: 't', rationale: 'r' }],
  ["store.withdraw('decision-a', 'gone')", 'POST', '/api/decisions/decision-a/withdraw', { reason: 'gone' }],
  ["store.reopen('decision-a')", 'POST', '/api/decisions/decision-a/reopen', {}],
  ["store.takeBack('S1-P1-a')", 'DELETE', '/api/nodes/S1-P1-a/lease', {}],
];

for (const [call, method, path, body] of WRITES) {
  test(`${call} sends ${method} ${path} with its JSON body`, async () => {
    const { page, rec, toasts } = started({ answer: () => jsonResponse(200, {}) });
    assert.equal(await page.run(call), true);
    assert.equal(rec.fetches.length, 1);
    const [sent] = rec.fetches;
    assert.deepEqual([sent.url, sent.method, clone(sent.headers), JSON.parse(sent.body)], [path, method, { 'Content-Type': 'application/json' }, body]);
    assert.deepEqual(toasts(), []);
  });

  test(`${call} refused shows the detail and leaves the estate as it was`, async () => {
    const { page, get, toasts, calls } = started({ answer: () => jsonResponse(409, { detail: `${method} refused` }) });
    const before = get('store.estate');
    assert.equal(await page.run(call), false);
    assert.deepEqual(toasts(), [`${method} refused`]);
    assert.deepEqual(get('store.estate'), before);
    assert.equal(calls(), 0);
  });
}

test('a refusal whose detail is a validation list shows each message, and one with no JSON its status', async () => {
  let next;
  const { page, toasts } = started({ answer: () => next });
  next = jsonResponse(422, { detail: [{ msg: 'Field required' }, { msg: 'Too long' }] });
  await page.run("store.answer('decision-a', {})");
  next = { ok: false, status: 502, json: async () => JSON.parse('<html>') };
  await page.run("store.reopen('decision-a')");
  next = Promise.reject(new TypeError('Failed to fetch'));
  next.catch(() => {});
  await page.run("store.reopen('decision-a')");
  assert.deepEqual(toasts(), ['Field required; Too long', 'HTTP 502', 'Failed to fetch']);
});

test('a write for an id that is no node id is refused before any request', async () => {
  const { page, rec, toasts } = started({ answer: () => jsonResponse(200, {}) });
  for (const id of ['..', '../x', 'a/../b', 'a//b', '/a', '']) {
    assert.equal(await page.run(`store.takeBack(${JSON.stringify(id)})`), false, id);
  }
  assert.equal(rec.fetches.length, 0);
  assert.deepEqual(toasts().length, 6);
});

test('a decision id holding a slash is posted to its path, each segment encoded', async () => {
  const { page, rec, toasts } = started({ answer: () => jsonResponse(200, {}) });
  assert.equal(await page.run("store.reopen('repo/d 1')"), true);
  assert.deepEqual(rec.fetches.map((f) => f.url), ['/api/decisions/repo/d%201/reopen']);
  assert.deepEqual(toasts(), []);
});

function staticPage() {
  const { expected } = liveFrames();
  const data = { estate: expected.estate, events: expected.windows.timeline, bodies: expected.bodies };
  return { ...open({ staticData: data }), data };
}

test('with STATIC_DATA the store reads it, opens no socket and keeps every body whatever it watches', () => {
  const { page, rec, get, data } = staticPage();
  assert.equal(rec.sockets, 0);
  assert.deepEqual(get('store.estate'), data.estate);
  page.run('store.watch([])');
  for (const id of Object.keys(data.bodies)) assert.deepEqual(get(`store.body(${JSON.stringify(id)})`), data.bodies[id]);
});

test('a static window holds what the server answers for the same window, for each bound', async () => {
  const { filters } = liveFrames();
  const { page, get, calls } = staticPage();
  for (const [w, answer] of filters) {
    page.run(`store.setWindow('item', ${JSON.stringify(w)})`);
    assert.deepEqual(get('store.windows.item'), answer, JSON.stringify(w));
  }
  assert.equal(calls(), 0);
  await new Promise((r) => setImmediate(r));
  assert.equal(calls(), filters.length);
});

test('a static window holds at most 5000 events and counts them all', () => {
  const events = Array.from({ length: 5001 }, (_, i) => ({ id: `h${i}`, t: '2026-01-01T00:00:00+00:00', node: null, type: 'edits' }));
  const { page, get } = open({ staticData: { estate: { meta: {}, nodes: {}, runs: [], decisions: [] }, events: { events, total: 5001 }, bodies: {} } });
  page.run("store.setWindow('timeline', {})");
  assert.deepEqual(get('[store.windows.timeline.events.length, store.windows.timeline.total]'), [5000, 5001]);
});

test('store.event in a static export answers from its events and never fetches', async () => {
  const { page, rec, data } = staticPage();
  const last = data.events.events.at(-1);
  assert.deepEqual(clone(await page.run(`store.event(${JSON.stringify(last.id)})`)), last);
  assert.equal(await page.run("store.event('h999999')"), null);
  assert.equal(rec.fetches.length, 0);
});

test('setNotify asks the browser once when not yet granted, and stays off when refused', async () => {
  const granted = open({ permission: 'granted' });
  assert.equal(await granted.page.run('store.setNotify(true)'), true);
  assert.equal(granted.rec.asked, 0);
  const asks = open({ permission: 'default', grant: 'granted' });
  assert.equal(await asks.page.run('store.setNotify(true)'), true);
  assert.equal(asks.get('store.notify'), true);
  assert.equal(asks.rec.asked, 1);
  assert.equal(await asks.page.run('store.setNotify(false)'), false);
  assert.equal(asks.rec.asked, 1);
  const refused = open({ permission: 'default', grant: 'denied' });
  assert.equal(await refused.page.run('store.setNotify(true)'), false);
  assert.equal(refused.get('store.notify'), false);
});

test('setNotify stays off where the browser has no notifications', async () => {
  const { page, get } = open();
  page.run('delete window.Notification');
  assert.equal(await page.run('store.setNotify(true)'), false);
  assert.equal(get('store.notify'), false);
});

const RAISING = [
  ['a new open decision', { op: 'decision', decision: decision('decision-n', '2026-02-01T00:00:00+00:00') }, ['decision-n?', 'decision-n']],
  ['a decision reopened', { op: 'decision', decision: decision('decision-a', '2026-01-01T00:00:00+00:00', { state: 'open' }) }, null],
  ['a task failing', { op: 'node', node: node('S1-P1-a', { status: 'FAILED' }) }, ['S1-P1-a failed', 'S1-P1-a']],
  ['a run held', { op: 'run', run: run('h1', '2026-01-01T00:00:00+00:00', { outcome: 'held' }) }, ['S1-P1-a held', 'implement']],
];

for (const [what, item, note] of RAISING) {
  test(`with notify on, ${what} raises ${note ? 'one notification' : 'none, as it was open already'}`, async () => {
    const { page, rec } = started();
    await page.run('store.setNotify(true)');
    rec.socket.message(update(item));
    rec.socket.message(update(item));
    assert.deepEqual(rec.notes, note ? [note] : []);
  });
}

test('with notify on, a decision reopened after an answer raises one notification', async () => {
  const { page, rec } = started();
  await page.run('store.setNotify(true)');
  rec.socket.message(update({ op: 'decision', decision: decision('decision-a', '2026-01-01T00:00:00+00:00', { state: 'answered' }) }));
  rec.socket.message(update({ op: 'decision', decision: decision('decision-a', '2026-01-01T00:00:00+00:00') }));
  assert.deepEqual(rec.notes, [['decision-a?', 'decision-a']]);
});

test('with notify on, a run that stays running and a decision answered raise none', async () => {
  const { page, rec } = started();
  await page.run('store.setNotify(true)');
  rec.socket.message(
    update(
      { op: 'run', run: run('h2', '2026-01-02T00:00:00+00:00') },
      { op: 'node', node: node('S1-P1-b', { status: 'IMPLEMENTING' }) },
      { op: 'decision', decision: decision('decision-z', '2026-02-01T00:00:00+00:00', { state: 'answered' }) },
    ),
  );
  assert.deepEqual(rec.notes, []);
});

test('a snapshot holding an open decision, a failed task and a held run raises none', async () => {
  const { page, rec } = started();
  await page.run('store.setNotify(true)');
  const s = snapshot();
  s.estate.nodes['S1-P1-a'].status = 'FAILED';
  s.estate.runs[0].outcome = 'held';
  s.estate.decisions.push(decision('decision-n', '2026-02-01T00:00:00+00:00'));
  rec.socket.message(s);
  assert.deepEqual(rec.notes, []);
});

test('with notify off, an open decision, a failed task and a held run raise none', () => {
  const { rec } = started();
  rec.socket.message(update(...RAISING.map(([, item]) => item)));
  assert.deepEqual(rec.notes, []);
});

test('an update whose op throws is answered with a reset subscribe and leaves the frame loop alive', () => {
  const { rec, get } = started();
  const sent = rec.socket.sent.length;
  const errors = [];
  const log = console.error;
  console.error = (e) => errors.push(e);
  try {
    rec.socket.message(update({ op: 'event', names: ['item'], event: { id: 'h9' } }));
  } finally {
    console.error = log;
  }
  assert.equal(errors.length, 1);
  assert.equal(rec.socket.sent.length, sent + 1);
  assert.equal(rec.socket.sent.at(-1).reset, true);
  rec.socket.message(update({ op: 'window', name: 'timeline', events: [], total: 3 }));
  assert.equal(get('store.windows.timeline.total'), 3);
});

const landing = (id, startedAt, extra = {}) => ({ id, node: 'S1-P1-a', state: 'running', started_at: startedAt, phases: [], rows: [], ...extra });

test('a landing op adds the landing by start then id, replaces it in place and a drop removes it', () => {
  const { rec, get } = started();
  rec.socket.message(update(
    { op: 'landing', landing: landing('land-b', '2026-01-01T02:00:00Z') },
    { op: 'landing', landing: landing('land-c', '2026-01-01T01:00:00Z') },
    { op: 'landing', landing: landing('land-a', '2026-01-01T02:00:00Z') },
  ));
  assert.deepEqual(get('store.estate.landings.map((x) => x.id)'), ['land-c', 'land-a', 'land-b']);
  rec.socket.message(update({ op: 'landing', landing: landing('land-a', '2026-01-01T02:00:00Z', { state: 'succeeded' }) }));
  assert.deepEqual(get('store.estate.landings.map((x) => x.state)'), ['running', 'succeeded', 'running']);
  rec.socket.message(update({ op: 'drop', kind: 'landing', id: 'land-c' }));
  assert.deepEqual(get('store.estate.landings.map((x) => x.id)'), ['land-a', 'land-b']);
});

test('a frame from another build reloads the page once and applies nothing', () => {
  const { page, rec, get, calls } = started();
  const before = get('store.estate');
  rec.socket.message({ ...update({ op: 'landing', landing: landing('land-a', '2026-01-01T02:00:00Z') }, { op: 'meta', meta: { estate: 'other' } }), bundle: 'another-build' });
  rec.socket.message({ ...snapshot({ estate: { meta: {}, nodes: {}, runs: [], decisions: [], landings: [] } }), bundle: 'another-build' });
  assert.equal(page.window.location.reloads, 1);
  assert.deepEqual(get('store.estate.landings'), []);
  assert.deepEqual(get('store.estate').meta, before.meta);
  assert.equal(calls(), 0);
});

test('an op the page has no handler for on a matching build throws and resubscribes once with reset', () => {
  const { rec } = started();
  const sent = rec.socket.sent.length;
  const log = console.error;
  const errors = [];
  console.error = (e) => errors.push(e);
  try {
    rec.socket.message(update({ op: 'unheard-of' }));
  } finally {
    console.error = log;
  }
  assert.equal(errors.length, 1);
  assert.equal(rec.socket.sent.length, sent + 1);
  assert.equal(rec.socket.sent.at(-1).reset, true);
});
