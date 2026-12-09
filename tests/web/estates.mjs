import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { cpSync, existsSync, mkdtempSync, readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('../..', import.meta.url));

function uv(args, options = {}) {
  return execFileSync('uv', ['run', ...args], {
    cwd: ROOT,
    maxBuffer: 1 << 30,
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'inherit'],
    ...options,
  });
}

function variantDir(variant) {
  return path.dirname(uv(['python', 'tests/support/seeds.py', variant]).trim());
}

/** `tm web export` of a copy of the cached `full` estate, after `prepare(root)` has written to the copy. */
export function exportedFull(prepare = () => {}) {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'tm-export-'));
  try {
    const root = path.join(dir, 'estate');
    cpSync(path.join(variantDir('full'), 'estate'), root, { recursive: true, verbatimSymlinks: true });
    prepare(root);
    const out = path.join(dir, 'export.html');
    uv(['tm', 'web', 'export', '-o', out, '-C', root]);
    return readFileSync(out, 'utf8');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const STATIC = path.join(ROOT, 'src/taskmanager/web/static');

/** Every file the page is built from, which a live frame names through its bundle hash. */
function staticFiles(dir = STATIC) {
  return readdirSync(dir, { withFileTypes: true })
    .sort((x, y) => (x.name < y.name ? -1 : 1))
    .flatMap((e) => (e.isDirectory() ? staticFiles(path.join(dir, e.name)) : [path.join(dir, e.name)]));
}

/** The JSON a `tests/web` recorder prints, produced once per recorder and static-bundle hash and read from the seed cache afterwards. */
export function recorded(script) {
  const file = path.join(ROOT, 'tests/web', script);
  const digest = createHash('sha256').update(readFileSync(file));
  staticFiles().forEach((f) => digest.update(f).update(readFileSync(f)));
  const key = digest.digest('hex').slice(0, 16);
  const cached = path.join(variantDir('empty'), `${script}-${key}.json`);
  if (existsSync(cached)) return JSON.parse(readFileSync(cached, 'utf8'));
  const out = uv(['python', `tests/web/${script}`], { timeout: 300_000 });
  const staging = `${cached}.${process.pid}`;
  writeFileSync(staging, out);
  renameSync(staging, cached);
  return JSON.parse(out);
}
