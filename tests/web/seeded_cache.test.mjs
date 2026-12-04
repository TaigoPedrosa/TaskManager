import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../..', import.meta.url));
const cache = mkdtempSync(join(tmpdir(), 'tm-seed-cache-'));
process.env.TM_SEED_CACHE = cache;
const { seeded } = await import('./seeded.mjs');

after(() => rmSync(cache, { recursive: true, force: true }));

const pathOf = (variant) =>
  execFileSync('uv', ['run', 'python', 'tests/support/seeds.py', variant], {
    cwd: root,
    encoding: 'utf8',
    env: process.env,
  }).trim();

test('seeded reads the seed.json the python side built, and asking again builds nothing', () => {
  const path = pathOf('empty');
  const built = statSync(path).mtimeMs;

  assert.deepEqual(seeded('empty'), JSON.parse(readFileSync(path, 'utf8')));
  assert.equal(pathOf('empty'), path);
  assert.equal(statSync(path).mtimeMs, built);
  assert.ok(path.startsWith(cache));
});
