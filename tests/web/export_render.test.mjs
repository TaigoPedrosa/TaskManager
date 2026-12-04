import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { openPage, waitFor } from './browser.mjs';
import { exportedFull } from './estates.mjs';

const ROOT = fileURLToPath(new URL('../..', import.meta.url));
const HOSTILE = '<!--<script>window.x=1</script>';

function exported() {
  return exportedFull((root) => {
    const file = path.join(root, 'context.md');
    // A code span, because the panel sanitises raw markup away and this must read back as text.
    writeFileSync(file, `\`${HOSTILE}\``);
    execFileSync('uv', ['run', 'tm', 'section', 'set', 'S1:context', '--file', file, '-C', root], { cwd: ROOT, stdio: 'ignore' });
  });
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
