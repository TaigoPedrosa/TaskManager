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

const IDENTITY = ['id', 'kind', 'title', 'parent', 'children', 'deps', 'dependents', 'created', 'archived', 'repo', 'target', 'branch', 'files'];

/**
 * A deep copy of `data` in which the first `n` READY tasks of `S1-P1` are landed as `full`'s
 * `S1-P1-landed` is, each run ending inside the hour before `estate.meta.now`: the Now board's
 * landed window, Stats' default window and the Timeline's last 24 hours all hold them.
 */
export function withLandedRuns(data, n) {
  const out = structuredClone(data);
  const full = seeded('full').estate;
  const model = full.nodes['S1-P1-landed'];
  const steps = full.runs.filter((r) => r.node === model.id);
  const now = Date.parse(out.estate.meta.now);
  const slot = 3600000 / (n + 1);
  const picked = Object.values(out.estate.nodes)
    .filter((t) => t.kind === 'task' && t.parent === 'S1-P1' && t.status === 'READY')
    .slice(0, n);
  const runs = picked.flatMap((t, i) => {
    for (const key of Object.keys(model)) if (!IDENTITY.includes(key)) t[key] = structuredClone(model[key]);
    const end = now - (n - i) * slot;
    return steps.map((r, k) => {
      const done = end - (steps.length - 1 - k) * (slot / steps.length / 2);
      const id = `r${i}${r.step[0]}`;
      return {
        ...r, id, node: t.id, start_ev: `s${id}`, end_ev: `e${id}`,
        start: new Date(done - slot / steps.length / 2).toISOString(), end: new Date(done).toISOString(),
      };
    });
  });
  out.estate.runs = [...out.estate.runs, ...runs].sort((x, y) => Date.parse(x.start) - Date.parse(y.start) || (x.id < y.id ? -1 : 1));
  return out;
}
