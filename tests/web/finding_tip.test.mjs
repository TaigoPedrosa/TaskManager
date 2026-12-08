import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

// The seed files this task's finding with `tm finding add` after its implement step committed.
const ID = 'S1-P1-fixing';

function findingsOf(data) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: `/#/now?item=${ID}&tab=findings` });
}

const tips = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#pbody .crow [data-tip^="filed at "]')].map((e) => [e.textContent, e.dataset.tip]))`).then(JSON.parse);

test("the CLI's finding reaches the body with the tip its branch stood at", () => {
  const [finding] = seeded('full').bodies[ID].findings;

  assert.deepEqual(Object.keys(finding.tip), ['core']);
  assert.match(finding.tip.core, /^[0-9a-f]{40}$/);
});

test('the panel draws a finding\'s tip as its short commit, the full one on hover', async () => {
  const data = structuredClone(seeded('full'));
  const [finding] = data.bodies[ID].findings;
  const page = await openPage({ variant: 'full', path: `/#/now?item=${ID}&tab=findings` });
  try {
    assert.deepEqual(await tips(page), [[finding.tip.core.slice(0, 7), `filed at core ${finding.tip.core}`]]);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a tip in two repositories names each; a finding with no tip draws none', async () => {
  const data = structuredClone(seeded('full'));
  const [finding] = data.bodies[ID].findings;
  const sha = (c) => c.repeat(40);
  data.bodies[ID].findings = [
    { ...finding, tip: { api: sha('a'), core: sha('b') } },
    { ...finding, number: 2, tip: null },
  ];
  const page = await findingsOf(data);
  try {
    assert.deepEqual(await tips(page), [
      [`api ${sha('a').slice(0, 7)}`, `filed at api ${sha('a')}`],
      [`core ${sha('b').slice(0, 7)}`, `filed at core ${sha('b')}`],
    ]);
    const rows = await page.eval(`[...document.querySelectorAll('#pbody .sect .crow')].map((r) => r.querySelectorAll('[data-tip^="filed at "]').length)`);
    assert.deepEqual(rows, [2, 0]);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});
