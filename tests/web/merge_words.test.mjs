import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const TASK = 'S1-P1-landed';
const TARGET = 'release/9.9';

function target() {
  const data = structuredClone(seeded('full'));
  const chain = data.bodies[TASK].node.base_chain;
  chain[chain.length - 1] = TARGET;
  return data;
}

async function open(path) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(target()).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path, width: 1440 });
}

const texts = (page, sel) => page.eval(`[...document.querySelectorAll(${JSON.stringify(sel)})].map((e) => e.textContent.trim())`);

async function closing(page, fn) {
  try {
    await fn();
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
}

test("a task's strip ends on a Merge cell that names its spec's target branch", async () => {
  const page = await open(`/#/now?item=${TASK}`);
  await closing(page, async () => {
    const last = await page.eval(`(() => { const c = [...document.querySelectorAll('#pbody .strip .cell')].at(-1); return [c.querySelector('.nm').textContent, c.querySelector('.c2').textContent.trim(), c.querySelector('.c2 [data-tip]').dataset.tip]; })()`);
    assert.deepEqual(last, ['Merge', TARGET, `merges into ${TARGET}`]);
    assert.equal(await page.eval(`document.querySelector('#pbody .strip').textContent.includes('main')`), false);
  });
});

test('the Timeline row and the Stats labels say Merges and Merged', async () => {
  const timeline = await open('/#/timeline');
  await closing(timeline, async () => {
    assert.equal(await timeline.eval(`TL_TYPES.some(([k, label]) => k === 'merges' && label === 'Merges')`), true);
  });
  const stats = await open('/#/stats');
  await closing(stats, async () => {
    const labels = await texts(stats, '.tile .tl');
    assert.ok(labels.includes('Merged') && labels.includes('Merges') && labels.includes('Merge time'), labels.join());
    assert.ok((await texts(stats, '.chart h3')).some((t) => t.startsWith('Merged')));
  });
});

test('the Map tip of a spec reads merges at wave', async () => {
  const page = await open('/#/map');
  await closing(page, async () => {
    const tip = await page.eval(`document.querySelector('.mapmerge').dataset.tip`);
    assert.match(tip, /^merges at wave \d+$/);
  });
});
