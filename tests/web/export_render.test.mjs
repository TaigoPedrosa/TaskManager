import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { openPage, waitFor } from './browser.mjs';

const ROOT = fileURLToPath(new URL('../..', import.meta.url));
const HOSTILE = '<!--<script>window.x=1</script>';

function run(cmd, args) {
  return execFileSync('uv', ['run', cmd, ...args], { cwd: ROOT, maxBuffer: 1 << 30, encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] });
}

function exported() {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'tm-export-'));
  try {
    run('python', ['tests/web/seed_estate.py', 'full', '--root', dir]);
    const file = path.join(dir, 'context.md');
    // A code span, because the panel sanitises raw markup away and this must read back as text.
    writeFileSync(file, `\`${HOSTILE}\``);
    run('tm', ['section', 'set', 'S1:context', '--file', file, '-C', dir]);
    const out = path.join(dir, 'export.html');
    run('tm', ['web', 'export', '-o', out, '-C', dir]);
    return readFileSync(out, 'utf8');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

test('an export whose spec context holds script markup runs, lists the seeded tasks and shows the markup as text', async () => {
  const html = exported();
  const page = await openPage({ html, path: '/#/now?item=S1&tab=overview' });
  try {
    await waitFor(() => page.eval(`document.querySelector("#pbody .mdx") !== null`), "the panel sections");
    assert.deepEqual(page.errors, []);
    assert.equal(await page.eval('typeof window.x'), 'undefined');
    assert.ok((await page.eval(`document.querySelectorAll('.card').length`)) > 0, 'the Now view lists tasks');
    assert.ok(await page.eval(`document.getElementById('pbody').textContent.includes(${JSON.stringify(HOSTILE)})`), 'the section reads literally');
  } finally {
    await page.close();
  }
});
