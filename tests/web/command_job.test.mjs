import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const texts = (page, sel) => page.eval(`[...document.querySelectorAll(${JSON.stringify(sel)})].map((e) => e.textContent.trim())`);

async function openData(data, item) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: `/#/now?item=${item}`, width: 1440 });
}

async function closing(page, fn) {
  try {
    await fn();
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
}

const RUN = ['uv', 'run', 'pytest', '-q', 'tests/test_report.py'];

test('a command its step runs detached is a running command job on the step, with no token in it', () => {
  const jobs = seeded('full').bodies['S1-P1-implementing'].jobs;
  assert.equal(jobs.length, 1);
  const [job] = jobs;
  assert.deepEqual([job.kind, job.state, job.step], ['command', 'running', 'implement']);
  assert.deepEqual(job.result.command, RUN);
  assert.deepEqual(Object.keys(job.result).sort(), ['command', 'cwd']);
});

test('Held by draws a running command next to the lease it runs under, its job id as the tip', async () => {
  const page = await openPage({ variant: 'full', path: '/#/now?item=S1-P1-implementing', width: 1440 });
  await closing(page, async () => {
    assert.deepEqual(await texts(page, '.facts .v .chip'), ['agent-i', RUN.join(' ')]);
    const job = seeded('full').bodies['S1-P1-implementing'].jobs[0];
    assert.equal(await page.eval(`${q('.facts .v .chip:last-of-type')}.dataset.tip`), job.id);
  });
});

test('an ended command job holds nothing, and the Merge cell still reads the landing before it', async () => {
  const d = structuredClone(seeded('full'));
  const b = d.bodies['S1-P1-landed'];
  const land = b.jobs.at(-1);
  b.jobs.push({ ...land, id: 'command-0', kind: 'command', state: 'failed', step: 'implement', result: { command: RUN, cwd: '.', exit_code: 3 } });
  const page = await openData(d, 'S1-P1-landed');
  await closing(page, async () => {
    assert.equal(await page.eval(q('.facts')), null);
    await page.eval(`[...document.querySelectorAll('.strip .cell')].find((c) => c.textContent.includes('Merge')).dispatchEvent(new FocusEvent('focusin', { bubbles: true }))`);
    const tip = await page.eval(`document.getElementById('tip').textContent`);
    assert.match(tip, /^landing succeeded\nstep verify\n/);
  });
});
