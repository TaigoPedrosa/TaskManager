import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { FakeSocket, loadPage } from './dom.mjs';

const ROOT = fileURLToPath(new URL('../..', import.meta.url));

function run(cmd, args) {
  return execFileSync('uv', ['run', cmd, ...args], { cwd: ROOT, maxBuffer: 1 << 30, encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] });
}

function exported() {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'tm-export-seam-'));
  try {
    run('python', ['tests/web/seed_estate.py', 'full', '--root', dir]);
    const out = path.join(dir, 'export.html');
    run('tm', ['web', 'export', '-o', out, '-C', dir]);
    return readFileSync(out, 'utf8');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const html = exported();
const data = JSON.parse(/<script>window\.STATIC_DATA = (.*?);<\/script>/s.exec(html)[1]);

function open(url) {
  FakeSocket.last = null;
  return loadPage({ html, url });
}

test('store.js reads the export: its estate, its events in the windows, no socket', async () => {
  assert.ok(data.events.events.length > 0);
  const page = open('/export.html#/now');
  assert.equal(FakeSocket.last, null);
  assert.deepEqual(JSON.parse(page.run('JSON.stringify(store.estate)')), data.estate);
  page.run("store.setWindow('timeline', {})");
  await page.settle();
  const win = JSON.parse(page.run('JSON.stringify(store.windows.timeline)'));
  assert.equal(win.total, data.events.events.length);
  assert.deepEqual(win.events.map((e) => e.id), data.events.events.map((e) => e.id).slice(0, win.events.length));
});

test('/now renders the seeded tasks and opening an item sets the hash route', async () => {
  const page = open('/export.html#/now');
  await page.settle();
  const tasks = Object.values(data.estate.nodes).filter((n) => n.kind === 'task');
  assert.ok(tasks.length > 0);
  const cards = page.$$('.card');
  assert.ok(cards.length > 0);
  const ids = new Set(cards.map((c) => c.getAttribute('data-id')));
  assert.ok(tasks.some((t) => ids.has(t.id)), 'a seeded task is drawn');
  const id = cards[0].getAttribute('data-id');
  cards[0].dispatchEvent(new page.window.Event('click'));
  await page.settle();
  assert.equal(page.window.location.pathname, '/export.html');
  assert.equal(page.window.location.hash, `#/now?item=${id}`);
});
