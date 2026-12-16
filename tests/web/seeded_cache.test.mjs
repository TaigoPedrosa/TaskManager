import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { seeded } from './seeded.mjs';

const root = fileURLToPath(new URL('../..', import.meta.url));

const pathOf = (variant) =>
  execFileSync('uv', ['run', 'python', 'tests/support/seeds.py', variant], {
    cwd: root,
    encoding: 'utf8',
    env: process.env,
  }).trim();

test('seeded reads the seed.json the python side built, and asking again builds nothing', () => {
  const file = pathOf('empty');
  const built = statSync(file).mtimeMs;

  assert.deepEqual(seeded('empty'), JSON.parse(readFileSync(file, 'utf8')));
  assert.equal(seeded('empty'), seeded('empty'));
  assert.equal(pathOf('empty'), file);
  assert.equal(statSync(file).mtimeMs, built);
  if (process.env.TM_SEED_CACHE) {
    assert.ok(file.startsWith(path.resolve(process.env.TM_SEED_CACHE)));
  }
});
