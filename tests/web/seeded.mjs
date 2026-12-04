import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../..', import.meta.url));
const cache = new Map();

/** The `{estate, events, bodies}` of a variant, built once per run by tests/support/seeds.py. */
export function seeded(variant) {
  if (!cache.has(variant)) {
    const path = execFileSync('uv', ['run', 'python', 'tests/support/seeds.py', variant], {
      cwd: root,
      encoding: 'utf8',
    }).trim();
    cache.set(variant, JSON.parse(readFileSync(path, 'utf8')));
  }
  return cache.get(variant);
}
