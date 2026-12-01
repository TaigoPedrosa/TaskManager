import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { loadPage } from './dom.mjs';

const root = fileURLToPath(new URL('../..', import.meta.url));

// The real LiveHub's frames over the `full` seed's CLI writes (`record_frames.py`).
const recorded = JSON.parse(
  execFileSync('uv', ['run', 'python', 'tests/web/record_frames.py'], {
    cwd: root,
    encoding: 'utf8',
    maxBuffer: 1 << 30,
    timeout: 300_000,
  }),
);

test('the first snapshot and every recorded update leave store.js equal to a fresh snapshot', () => {
  const { watch, windows, frames, expected } = recorded;
  const page = loadPage({ url: '/now' });
  page.run(`store.watch(${JSON.stringify(watch)}); ${Object.entries(windows)
    .map(([name, w]) => `store.setWindow(${JSON.stringify(name)}, ${JSON.stringify(w)})`)
    .join('; ')}`);
  const socket = page.socket;
  socket.open();
  const subscribed = socket.sent.at(-1);
  assert.deepEqual([subscribed.watch, subscribed.windows], [watch, windows]);

  assert.equal(frames[0].type, 'snapshot');
  assert.ok(frames.length > 1);
  for (const frame of frames) socket.message(frame);

  const get = (expr) => JSON.parse(page.run(`JSON.stringify(${expr})`));
  // `meta.now` moves with every build, and the server sends no `meta` op for that alone.
  const { now, ...meta } = get('store.estate.meta');
  const { now: freshNow, ...freshMeta } = expected.estate.meta;
  assert.ok(freshNow);
  assert.deepEqual(meta, freshMeta);
  assert.deepEqual({ ...get('store.estate'), meta: null }, { ...expected.estate, meta: null });
  assert.deepEqual(get('store.windows'), expected.windows);
  assert.deepEqual(Object.keys(expected.bodies).sort(), watch.filter((id) => id in expected.bodies).sort());
  for (const id of Object.keys(expected.bodies)) {
    assert.deepEqual(get(`store.body(${JSON.stringify(id)})`), expected.bodies[id], id);
  }
});
