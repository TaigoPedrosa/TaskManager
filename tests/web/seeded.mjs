import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../..', import.meta.url));
const cache = new Map();

/** The `{estate, events, bodies}` of a variant seeded through the real CLI, run once per process. */
export function seeded(variant) {
  if (!cache.has(variant)) {
    const out = execFileSync('uv', ['run', 'python', 'tests/web/seed_estate.py', variant], {
      cwd: root,
      maxBuffer: 1 << 30,
      encoding: 'utf8',
    });
    cache.set(variant, JSON.parse(out));
  }
  return cache.get(variant);
}
