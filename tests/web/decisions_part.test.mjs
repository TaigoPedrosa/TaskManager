import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const texts = (page, sel) => page.eval(`[...document.querySelectorAll(${JSON.stringify(sel)})].map((e) => e.textContent.trim())`);

async function open(decisions) {
  const data = structuredClone(seeded('full'));
  data.bodies['S1-P1-landed'].decisions = decisions;
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: '/#/now?item=S1-P1-landed&tab=overview', width: 1440 });
}

const sections = (page) => texts(page, '#pbody .sect h3');

test('the overview lists each answered decision with its answer and the owner note as Markdown', async () => {
  const page = await open([
    { id: 'decision-D1', question: 'Ship the `wave`?', option: 'go', label: 'Go now', note: 'After **the freeze**.', stage: 'claim' },
    { id: 'decision-D2', question: 'Land now?', option: null, label: 'a custom answer', note: '', stage: 'landing' },
  ]);
  try {
    assert.ok((await sections(page)).some((t) => t.startsWith('Decisions')));
    const rows = await texts(page, '#pbody .crow');
    const first = rows.find((t) => t.includes('Ship the wave?'));
    assert.ok(first.includes('decision-D1') && first.includes('Go now') && first.includes('After the freeze.'));
    assert.equal(await page.eval(`document.querySelectorAll('#pbody .crow strong').length > 0`), true);
    const second = rows.find((t) => t.includes('Land now?'));
    assert.ok(second.includes('decision-D2 · landing') && second.includes('a custom answer'));
  } finally {
    await page.close();
  }
});

test('a node with no answered decision draws no Decisions section', async () => {
  const page = await open([]);
  try {
    assert.equal((await sections(page)).some((t) => t.startsWith('Decisions')), false);
  } finally {
    await page.close();
  }
});
