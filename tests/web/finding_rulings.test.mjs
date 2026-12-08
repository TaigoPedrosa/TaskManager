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

const rulings = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#pbody .sect .crow')].map((r) => { const e = r.querySelector('[data-ruling]'); return e ? [e.dataset.ruling, e.textContent.replace(/\\s+/g, ' ').trim()] : null; }))`).then(JSON.parse);

test("the CLI's finding reaches the body with no ruling until a decision rules on it", () => {
  const [finding] = seeded('full').bodies[ID].findings;

  assert.equal(finding.ruling, null);
  assert.equal(finding.ruled_by, null);
});

test('the panel draws each ruled finding with its ruling and the decision that carried it', async () => {
  const data = structuredClone(seeded('full'));
  const [finding] = data.bodies[ID].findings;
  data.bodies[ID].findings = [
    { ...finding, state: 'closed', ruling: 'dismissed', ruled_by: 'decision-D7' },
    { ...finding, number: 2, severity: 'minor', ruling: 'minor', ruled_by: 'decision-D8' },
    { ...finding, number: 3, ruling: null, ruled_by: null },
  ];
  const page = await findingsOf(data);
  try {
    assert.deepEqual(await rulings(page), [
      ['dismissed', 'Ruled dismissed decision-D7'],
      ['minor', 'Ruled minor decision-D8'],
      null,
    ]);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});
